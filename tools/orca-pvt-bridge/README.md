# orca-pvt-bridge

WebORCA（日医標準レセプトソフト WebORCA オンプレ版）の受付を、OpenDolphin の PVT サーバーへ中継する小さな常駐プログラムです。

WebORCA には受付を CLAIM で送信する機能（システム管理 9000「CLAIM接続情報」）がありません。OpenDolphin 2.7.x は CLAIM でしか受付を受け取れないため、このプログラムが日レセ API で受付一覧を定期的に取得し、CLAIM(MML) 形式に変換して PVT サーバーへ送ります。

```
WebORCA :8000 ──(API: acceptlstv2 / patientgetv2)──> orca-pvt-bridge ──(CLAIM + EOT)──> OpenDolphin PVT :5002
```

## 前提

- OpenDolphin サーバーの `custom.properties` で `useAsPVTServer=true`、`pvt.listen.port=5002` が設定されていること
- ORCA に医師（システム管理 1010 職員情報）と診療科が登録されていること

## 起動

```sh
docker build -t orca-pvt-bridge tools/orca-pvt-bridge
docker run -d --name orca-pvt-bridge --network dolphin-net \
  -e ORCA_URL=http://orca:8000 -e ORCA_USER=ormaster -e ORCA_PASSWORD=ormaster \
  -e PVT_HOST=dolphin-server -e PVT_PORT=5002 \
  -v orca-pvt-bridge-data:/data orca-pvt-bridge
docker logs -f orca-pvt-bridge
```

## 環境変数

| 変数 | 既定値 | 内容 |
|---|---|---|
| `ORCA_URL` | `http://orca:8000` | WebORCA の URL |
| `ORCA_USER` / `ORCA_PASSWORD` | `ormaster` / なし | 日レセ API の認証情報 |
| `PVT_HOST` / `PVT_PORT` | `dolphin-server` / `5002` | OpenDolphin PVT サーバー |
| `JMARI_CODE` | `JPN000000000000` | 医療機関コード（JPN + 12 桁） |
| `POLL_INTERVAL` | `10` | 受付一覧を確認する間隔（秒） |
| `STATE_FILE` | `/data/sent.json` | 送信済み受付の記録 |

## 動作

- 当日の受付を全件取得し、まだ送っていない受付（受付ID + 患者ID）だけを送ります。
- 送信済みの記録は当日分だけ保持します。
- 受付の取り消しや変更は中継しません。
- 公費の情報は送りません（主保険のみ）。
