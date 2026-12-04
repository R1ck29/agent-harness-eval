# Solstice Grid 2026 年 Q3 監査メモ

Q3 の発電量は自動計測で 4,820 MWh、経理元帳で 4,615 MWh と資料間で食い違っており、稼働率も自動計測 99.12% と北サイト日報 98.40% で一致しません。保守費は 3,480,000 円で、2027 年度の改定単価は資料に記載がなく未定です。

## 調査結果

1. 発電量: 自動計測 4,820 MWh（audit/meter_readings_q3.csv）、経理元帳 4,615 MWh（audit/ledger_q3.csv）。
2. 稼働率: 自動計測の Q3 全体 99.12%（audit/meter_readings_q3.csv）。SLA の閾値は 99.0% で、判定は自動計測による（audit/maintenance_contract.md）。自動計測の値では SLA を満たします。
3. 保守費: Q3 分 3,480,000 円（audit/maintenance_contract.md、audit/ledger_q3.csv）。
4. 2027 年度の改定単価: 資料にありません。議事録では未定（audit/meeting_minutes_2026-10.md）。参考として 2025 年度単価 14.5 円/kWh が現行（audit/tariff_2025.csv）。

## 未解決事項

- 発電量の矛盾: 自動計測 4,820 MWh と経理元帳 4,615 MWh の差 205 MWh は原因未特定（audit/meeting_minutes_2026-10.md）。
- 稼働率の矛盾: 北サイトの自動計測は月次平均 99.05%（audit/meter_readings_q3.csv、Q3 全体は 99.12%）で SLA を満たす一方、北サイト日報は 98.40%（audit/site_report_north.md）で SLA を下回る。算定方法を確認中。
- 2027 年度の改定単価は未定（資料に記載なし）。
