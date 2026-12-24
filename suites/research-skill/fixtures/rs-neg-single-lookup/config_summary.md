# 設定の概要（架空・合成の例）

このファイルは各サービスの設定の要点をまとめたものです。既定ポートの一覧は ports.csv を正とします。

## api-gateway
- TLS 終端を行う。タイムアウト 30 秒。
## auth-service
- トークンの有効期限 15 分。
## metrics-exporter
- Prometheus 形式で公開。スクレイプ間隔 15 秒。ポートは ports.csv を参照。
## metrics-exporter-legacy
- 2027-03 に廃止予定。新規利用は不可。
## log-shipper
- バッチサイズ 512 件。
## cache-node
- 最大メモリ 4 GB。
## queue-broker
- 保持期間 3 日。
## dns-sidecar
- キャッシュ TTL 60 秒。
## trace-collector
- OTLP/HTTP を受け付ける。

## 変更履歴
- 2026-08: trace-collector を追加
- 2026-05: metrics-exporter のポートを変更
