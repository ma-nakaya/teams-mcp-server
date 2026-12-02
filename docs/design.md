# 設計

## 結論

初期案の「PlaywrightでTeams Webを操作し、snapshotを解析する」方式は主経路から外した。DOMは頻繁に変わり、本文抽出の誤爆、ブラウザー常駐、画面ロック、並行操作の競合が避けにくいためである。

代わりに、Teamsクライアント自身が利用する通信を小さなAPIクライアントとして実装する。

## 非公式性とサポート境界

本プロジェクトはMicrosoftによる公式提供、承認、提携、サポートを受けたものではない。Teams Webの非公開APIを利用するため、Microsoftの製品仕様や外部統合契約として互換性を期待してはならない。利用者は所属組織の規約、情報管理、条件付きアクセス、対象データへの権限を確認し、内部API変更への追従と運用停止の判断を自身で行う。

```text
MCP client
    |
    v
TeamsService ---- WriteGuard (default deny / exact allowlist / per-call confirm)
    |          `-- ReadStateWriteGuard (separate gate / explicit boundary)
    |
    +---- Chat Service -------- DM / group / meeting / channel content / send
    |
    +---- CSA ----------------- teams / channels metadata
    |
    +---- AMS ----------------- meeting transcript (VTT)
    |
    +---- Substrate search ---- message search
    |
    +---- SharePoint (GET) ---- attachment download
    |
    v
AuthManager ---- OAuth device code ---- Microsoft sign-in
    |
    +---- Windows Credential Manager (long-lived secrets)
    +---- file lock (cross-process refresh exclusion)
```

Graph APIはスコープ要求にも通信先にも含めない。Playwright、Selenium、ブラウザーのCookie抽出も行わない。

### 追加したresource token（2026-11）

既存のrefresh tokenから、resourceごとのBearerを取得する。

| resource | 用途 | 境界 |
|---|---|---|
| `chatsvcagg.teams.microsoft.com` | CSA snapshot | 既存 |
| `substrate.office.com` | `search_messages` | 送信先は`substrate.office.com`に固定 |
| `https://{host}.sharepoint.com` | `download_attachment` | ホストごとにcache。GETだけを送り、事前認可URLへのredirectにはtokenを付けない |

SharePoint用tokenには、本人の権限の範囲で書き込みもできるscopeが付く。読み取り専用の用途に限定するため、`downloads.py`はGET以外の要求を持たない構造にする。この境界を広げる変更は、書き込みモデル（下記）と同じ三重ガードの設計なしに行わない。

request URLはログに出さない。署名付き文字起こしURLと事前認可されたダウンロードURLは、クエリに認証情報を含むためである。`config.configure_logging()`が、指定したログレベルに関係なくhttpx／httpcoreのloggerをWARNINGに固定する。

Windowsでは、保存するファイルにInternetゾーンのMark of the Web（`Zone.Identifier`）を付ける。Officeのマクロのブロックなどはこの印に基づくためである。印は一時ファイルに付けてからハードリンクで所定の名前に置くので、印のない状態でファイルが見えることはない。印を書けない保存先では保存しない。

## 認証境界

1. Teamsデスクトップ向け公開クライアントIDを既定値としてOAuth 2.0デバイスコードフローを開始する。
2. `https://api.spaces.skype.com/.default openid profile offline_access`だけを要求する。
3. 実テナントを解決し、Teams authzサービスで短命なSkypeトークンを発行する。
4. 更新トークンとSkypeトークンはOS資格情報ボルトに格納する。安全なkeyringがない環境では失敗させ、平文ファイルへフォールバックしない。
5. MCPレスポンス、例外、監査ログへトークン、Cookie、署名付き文字起こしURLを出さない。
6. `teams_auth_status`でも期限切れSkype tokenの自動更新を試み、LLMが更新可能な期限切れを再ログイン必須と誤判定しないよう`usable`と`reauthentication_required`を返す。

公開クライアントIDの再利用と非公開APIはMicrosoftの正式な外部統合契約ではない。組織が承認した独自公開クライアントを用意できる場合は`TEAMS_CLIENT_ID`で差し替える。

## 読み取りモデル

### DM・グループ・会議チャット

Chat Serviceのconversation一覧を共通入口にし、`threadProperties`とconversation IDから分類する。本文はJSONの`content`だけをHTMLテキスト化するため、Teams画面全体を誤って返すことはない。

過去方向のページングには`_metadata.backwardLink`を使う。リンク先ホストと認証リージョンが一致しない場合は拒否する。`syncState`は新着同期用であり、過去ログ取得には使わない。

自分の既読状態はChat Serviceの`threadProperties`から推測せず、CSA snapshotの`isRead`をconversation IDで結合して`read|unread|unknown`へ正規化する。対応するCSA recordがない場合やbooleanでない場合は`unknown`とし、未読へ寄せない。`unread_only`は明示的な`unread`だけを残す。

### チャネルスレッド

CSA aggregateからチーム／チャネルのメタデータを取得する。本文はChat Serviceのchannel conversationを読み、`rootMessageId`で親投稿と返信を分ける。特定スレッドは`channelId;messageid=rootId` conversationとして取得し、`Thread { root, replies }`へ正規化する。

channelの通常message既読はCSA `isMessageRead`、重要message既読は`isImportantMessageRead`を別fieldへ正規化する。これらをActivity feed、mention、通知badgeの統一未読状態とは扱わない。

### 会議ログ

`RichText/Media_CallRecording`メッセージのXMLから、成功済み録画に含まれる`amsTranscript`だけを選ぶ。AMSへ`Authorization: skype_token ...`でVTTを取得し、話者・開始・終了・本文へ変換する。署名付きURLへリダイレクトされた場合、Teamsトークンを外し、許可済みストレージホストにだけ接続する。

### AIリキャップ

AIリキャップ、AIノート、タスクはVTT文字起こしと同一ではない。Microsoftの説明ではAIノート等はExchange mailbox側、録画はOneDrive/SharePoint側にも関係する。

公開Web bundleとMITライセンスの現行参考実装からSubstrate `WorkingSetFiles`経路を特定し、対象テナントで実地検証した。2026-08-04はsubstrate audienceのトークン発行には成功したが、APIは`403 ErrorAccessDenied`を返した。2026-11-25の再調査では権限エラーではなくURL形式の`400`に変わったが、正しい要求形式は確定していない。Meeting Catchup／Meeting Artifacts／MCPSの設定値も観測したものの、安定した要求・応答契約は確定できていない。このため、通常のMCPツールはSubstrateを呼ばず、AIリキャップは`not_implemented`とし、文字起こしを「AIリキャップ」と偽装しない。

## 書き込みモデル

書き込みは技術的に可能でも、読み取りより事故影響が大きい。そこで次の条件をコード上で強制する。

- サーバー起動時設定`TEAMS_WRITES_ENABLED=true`
- `chat:<conversation-id>`または`channel:<team-id>/<channel-id>`の完全一致許可
- 個別呼び出しの`confirm=true`
- 最大4,000文字
- マーカーは付けない（2026-12-03に既定`[MCP]`マーカーを撤去）
- 監査ログは本文ではなくSHA-256

初期版では送信と返信だけを許可し、編集・削除・リアクションは実装しなかった。不可逆性やなりすまし範囲を広げないためである。2026-12-03に本人の明示依頼で編集・削除・リアクションを解禁した。条件は次のとおりで、送信と同じ三重ガード（有効化、宛先の完全一致、個別`confirm=true`）を前提とする。

- 編集・削除は自分の送信したメッセージだけを対象とし、実行前に会話から対象を取得して送信者が本人であることと未削除であることを確認する
- 削除は取り消し不可であることをツールの説明に明記する
- リアクションは自分のリアクションの付け外しに限る
- 監査ログには宛先、対象メッセージID、操作種別だけを残し、本文やトークンは残さない（編集時は文字数とSHA-256も残す）

### 既読位置の変更

既読化はmessage送信とは異なるが、Teams全clientへ同期し、chatのread receiptに影響し得る外部状態変更である。このため、message送信を有効化しても既読化を自動的には許可しない。

- `TEAMS_READ_STATE_WRITES_ENABLED=true`の専用gate
- `TEAMS_READ_STATE_ALLOWLIST`の`chat:<id>`または`channel:<team-id>/<channel-id>`完全一致
- 個別呼び出しの`confirm=true`
- `through_message_id`または実行時の最新を意味する`through_latest=true`の排他的な指定
- CSAのlatest messageと現在の`consumptionHorizon.originalArrivalTime`による境界検証
- 現在位置以下はPUTしない。latestより先、非10進数、32桁超は拒否
- read toolや要約toolからの暗黙呼び出しを禁止

許可後はChat Serviceのconversation `consumptionhorizon` propertyへ`<lastReadMessageId>;<readTimeMs>;0`をPUTする。成功時はCSA cacheを破棄する。監査ログには本文を含めず、許可したtargetだけを記録する。

## 故障モード

| 故障 | 挙動 |
|---|---|
| API変更 | 安定したエラーコードで停止。DOM操作へ自動フォールバックしない |
| 401 | ファイルロック下で1回だけ再発行して再試行 |
| 429 / 5xx | 上限付きリトライ |
| 未知ホスト | 認証ヘッダー送信前に拒否 |
| 巨大レスポンス | 設定済みバイト上限で拒否 |
| keyring不在 | 平文保存せず認証失敗 |
| 書き込み設定不足 | API呼び出し前に拒否 |
| 既読境界が不明／後退 | PUTせず安定したエラーまたは`already_read`を返す |

## 今後の検証順

1. デバイスコード認証とリージョン解決
2. conversation一覧、DM本文、会議チャット分類
3. チーム／チャネル一覧、親投稿、返信
4. 実際に文字起こしが存在する会議でAMS VTT
5. 専用テストチャット／チャネルだけをallowlistし、短いテスト投稿
6. AIリキャップ画面を利用できる専用テスト会議で、秘密除去したネットワーク記録を比較し、Meeting Catchup／Meeting Artifacts／MCPSの契約を調査
7. 専用chat／channelで既読化を実行し、CSA flag、他端末同期、read receiptへの影響を確認
