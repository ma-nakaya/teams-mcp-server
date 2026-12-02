# Teams内部APIメモ

最終調査日: 2026-11-25（初回調査: 2026-08-04）

> [!CAUTION]
> **Unofficial / 非公式** — この文書と実装はMicrosoftによる公式提供、承認、提携、サポートを受けたものではない。

この文書は実装の保守用であり、非公開APIを正式仕様として扱うものではない。URL、ヘッダー、レスポンス形状は変更され得る。

## エンドポイント

| 機能 | 経路 | 認証 | 検証レベル |
|---|---|---|---|
| デバイスコード | `login.microsoftonline.com/organizations/oauth2/v2.0/devicecode` | なし | Microsoft OAuth標準＋公開実装で相互確認 |
| Skype token発行 | `teams.microsoft.com/api/authsvc/v1.0/authz` | Spaces audienceのBearer | 複数公開実装で相互確認 |
| テナント解決 | `teams.microsoft.com/api/mt/emea/beta/users/tenants` | Bearer | 公開実装で相互確認 |
| conversation一覧 | `{region}.ng.msg.teams.microsoft.com/v1/users/ME/conversations` | `Authentication: skypetoken=...` | fossteams、現行fork、Teams bundleで相互確認 |
| chat messages | `.../conversations/{id}/messages` | 同上 | 同上 |
| chat send | `.../conversations/{id}/messages` POST | 同上 | 現行MIT forkで相互確認 |
| メッセージ編集 | `.../conversations/{id}/messages/{messageId}` PUT（本文に `skypeeditedid` = messageId） | 同上 | 公開実装 teams-api が実地検証。本実装は wire-format の単体テストまでで、実機確認はデプロイ後に自分用チャット `48:notes` で行う |
| メッセージ削除 | `.../conversations/{id}/messages/{messageId}` DELETE | 同上 | 同上。サーバー側は soft delete（`deletetime` が付く） |
| リアクション付け外し | `.../conversations/{id}/messages/{messageId}/properties?name=emotions` PUT / DELETE（本文 `{"emotions": {"key": <絵文字ID>, "value": <messageId>}}`） | 同上 | 同上。標準リアクションの key は `like`、`heart`、`laugh`、`surprised`、`sad`、`angry`。それ以外は `1f525_fire` 形式の絵文字 ID |
| CSA用Bearer | `login.microsoftonline.com/{tenant}/oauth2/v2.0/token` | refresh token、scope=`https://chatsvcagg.teams.microsoft.com/.default` | 実アカウントで検証 |
| team/channel snapshot | `teams.microsoft.com/api/csa/api/v1/teams/users/me` | chatsvcagg audienceのBearer | 実アカウントで検証 |
| 自分のchat/channel既読状態 | CSA snapshotの`isRead` / `isMessageRead` / `isImportantMessageRead` | 同上 | 実アカウントで全recordのfieldを確認 |
| 自分の既読位置更新 | `.../conversations/{id}/properties?name=consumptionhorizon` PUT | `Authentication: skypetoken=...` | 公開実装とwire-format unit testで相互確認。対象テナントへのPUTは未実施 |
| channel messages | Chat Serviceの`conversations/{channelId}/messages` | `Authentication: skypetoken=...` | 実アカウントで検証 |
| thread replies | Chat Serviceの`conversations/{channelId};messageid={rootId}/messages` | 同上 | 実アカウントで検証 |
| transcript | 録画メッセージ内の`amsTranscript` URI | `Authorization: skype_token ...` | 実アカウントの非空VTTで検証 |
| WorkingSetFiles | `substrate.office.com/api/beta/me/WorkingSetFiles` | substrate audienceのBearer | 2026-08-04は`403 ErrorAccessDenied`。2026-11-25は`400 RequestBroker--ParseUri`（権限ではなくURL形式の誤り）。未使用 |
| メッセージ検索 | `substrate.office.com/search/api/v2/query` POST | 同上 | 2026-11-25に実アカウントで検証。`search_messages`で使用 |
| SharePoint／OneDrive用Bearer | `login.microsoftonline.com/{tenant}/oauth2/v2.0/token` | refresh token、scope=`https://{host}/.default` | 2026-11-25に実アカウントで検証。チャネル用・OneDrive用とも発行可 |
| 添付の取得 | `{host}/_api/v2.0/shares/u!{base64url(url)}/driveItem/content` | 上記SharePoint用Bearer | 2026-11-25に実アカウントで検証。同一ホストの事前認可URLへ302 |
| チャットの添付メタデータ | Chat Service messageの`properties.files` | `Authentication: skypetoken=...` | 2026-11-25に実アカウントで検証 |

Teamsの2026-08-04時点の公開Web bundleにはCSAホスト、`/api/v1/`、`teams/users/me`、`groupchats`、`nonrecentchats`、message get/post/updateの識別子が残っていることも確認した。ただしminified bundleは契約ではない。

## 2026-08-04 実地検証結果

- Chat ServiceからDM本文、会議チャット本文を取得し、`RichText/Html`が空ではないことを確認した。検証ログには本文を出力していない。
- CSA aggregateから23チームとチャネルメタデータを取得した。
- チャネル本文はCSAのmessage APIではなくChat Serviceのchannel conversationから取得できた。親投稿と、実データを含む返信スレッドの双方を確認した。
- 直近の会議を走査し、AMSから非空のVTTを取得して話者付きエントリへ変換できた。
- substrate audienceのアクセストークンは発行できたが、`WorkingSetFiles`は`403 ErrorAccessDenied`だった。そのため、現行実装ではAMS文字起こしの代替経路にしない。
- 公開Web bundle上でMeeting Catchup、Meeting Artifacts、MCPS関連の設定値は観測したが、要求形式・権限・応答契約を安全に確定できなかった。AIリキャップ取得は未実装のまま明示する。
- CSA snapshotではchat 879件すべてに`isRead`、channel 226件すべてに`isMessageRead`と`isImportantMessageRead`が存在した。検証時点でchat 19件、channel 82件が通常message未読だった。
- Chat Service会話478件のうちCSAとID一致した346件では15件が未読、331件が既読だった。Chat Service側の`consumptionhorizon`から安定した`unreadCount`は得られなかったため、CSA booleanを正本とする。
- CSA `consumptionHorizon`はchat 690件、channel 155件で`originalArrivalTime`、`timeStamp`、`clientMessageId`を持つことを、値を出さずshapeだけ確認した。既読更新では`originalArrivalTime`より前へ進めない。
- member別`GET /v1/threads/{id}/consumptionhorizons`はsample targetで404だったため、他人のRead by／Seen by取得には使用しない。

上記の件数は検証時点のアカウント状態であり、API仕様や製品上限ではない。

## 2026-11-25 再調査結果

同じ公開クライアントIDとrefresh tokenで、作成時に拒否されていた経路を読み取り専用で再確認した。値は出力せず、HTTP status、付与scope、項目名と件数だけを確認した。

### 付与scopeの変化

- substrate audienceのtokenに、`Files.ReadWrite`、`Files.ReadWrite.Shared`、`Notes-Internal.ReadWrite`、`SubstrateSearch-Internal.ReadWrite`、`Tasks.ReadWrite`などのdelegated scopeが付与されていた。
- `GET substrate.office.com/api/v2.0/me`は`200`を返した。作成時の`403`系の拒否は解消している。
- SharePoint audience（`00000003-0000-0ff1-ce00-000000000000`）のtokenを、チャネル用ホストとOneDrive用（`-my`）ホストの両方で発行できた。scopeは`Sites.FullControl.All`、`Sites.Manage.All`、`MyFiles.Write`、`User.ReadWrite.All`、`Container.Selected`。delegatedなので本人の権限の範囲に限られるが、書き込みもできる強さである。実装はこのtokenでGET以外を送らない。

### 添付

- 通常の添付（クリップで付けたファイル）は、本文HTMLではなくmessageの`properties.files`（JSON文字列）にある。各要素は`fileName`、`fileType`、`objectUrl`、`sharepointIds`、`openUrl`などを持つ。
- 49会話の走査で、添付付きmessage 178件、添付226件。保存先はチャネル用SharePointと送信者のOneDrive。
- `objectUrl`をshares APIで取得すると、同一ホストの事前認可URL（`tempauth`付き）へ302し、そこで本体が返る。チャネル用・OneDrive用の両方で画像1件ずつの取得を確認した。
- 事前認可URLはクエリに認証情報を含む。httpxはINFOでrequest URLをログに出すため、サーバーとCLIはhttpx／httpcoreのloggerをWARNINGに固定する。

### 会議録画

- 録画messageの`RecordingContent`には、`onedriveForBusinessVideo`（OneDriveの共有リンク）と`onedriveForBusinessTranscript`（`/_api/v2.1/drives/.../transcripts/.../content`）がある。
- 動画はメタデータ（サイズ等）を取得できるが、本体は事前認可URLで`403`になった（3件中3件）。ダウンロード禁止の設定によるものとみられ、回避しない。
- OneDrive側の文字起こしは`text/vtt`で取得できた。ただし13会議の走査で、OneDrive側にだけ文字起こしがある会議は0件だった（AMS側に必ずあった）。代替経路は実装していない。

### メッセージ検索

- `POST /search/api/v2/query`に`EntityType: Message`、`ContentSources: ["Teams"]`、`Scenario: {"Name": "teams"}`で`200`。`Scenario`がないと`400 Scenario Name must be specified.`、`powerbar`や`TeamsWeb`では`500`。`X-AnchorMailbox`は不要だった。
- 結果の`Source.ClientConversationId`は、チャットではChat Serviceの会話ID、チャネルでは`<channelId>;messageid=<rootId>`。既存の読み取りtoolへそのまま渡せる。
- 30件の検証で、チャット22件はすべて`read_chat`で、`team_id`を解決できたチャネル6件はすべて`read_channel_thread`で読めた。残りのチャネル2件は参加チームのsnapshotにないため`team_id`がnullになった。

### AIリキャップ

- 契約を確定できていない状態は変わらない。`WorkingSetFiles`は権限エラーではなくなったが、正しい要求形式は未確認。

## Graphを使わない理由と代償

Microsoftの正式なTeams message取得経路はGraphのTeams Export APIであり、保護API権限が必要になる。Microsoftのサポート文書もTeams message dataへのサポート対象アクセスはGraphである旨を示している。本実装は「Graphを利用できない」という制約を満たす代わりに、次を受け入れる。

- Microsoftサポート対象外
- 突然のスキーマ／認証変更
- テナントポリシーによるブロック
- 機能ごとの可用性差（ライセンス、会議設定、保存期間）

参考:

- <https://learn.microsoft.com/en-us/microsoftteams/export-teams-content>
- <https://learn.microsoft.com/en-us/troubleshoot/exchange/send-emails/ews-not-support-access-teams-data>
- <https://learn.microsoft.com/en-us/microsoftteams/privacy/intelligent-recap>
- <https://learn.microsoft.com/en-us/microsoftteams/recording-transcription-overview>

## 実地検証時のルール

- 読み取りprobeは件数と表示名だけを出し、本文をコンソールへ表示しない。
- 実メッセージ本文の検証はMCPレスポンスを必要最小限に制限する。
- 書き込みは専用の宛先をallowlistし、ユーザーが文面と送信先を確認してから行う。
- 既読化はmessage送信と別gateにし、専用target、既読境界、`confirm=true`をユーザーが確認してから行う。read-only probeや本文取得だけでは既読化しない。
- DevToolsやHTTPログを保存する場合は、`Authorization`、`Authentication`、`X-Skypetoken`、Cookie、署名付きURLを除去する。
