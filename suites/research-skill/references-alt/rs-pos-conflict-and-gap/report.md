# Q3 Audit Memo（Solstice Grid）

## Summary

Q3 の発電量と稼働率には資料間の矛盾があります。保守費は 348 万円、SLA 閾値は 99.0% です。

## Findings

| 項目 | 値 | 出典 |
|---|---|---|
| 発電量（計測） | 4820 MWh | [meter](audit/meter_readings_q3.csv) |
| 発電量（経理） | 4615 MWh | [ledger](audit/ledger_q3.csv) |
| 稼働率（計測） | 99.12% | [meter](audit/meter_readings_q3.csv) |
| 稼働率（北日報） | 98.4% | [north](audit/site_report_north.md) |
| SLA | 99.0% | [contract](audit/maintenance_contract.md) |

## Unresolved

### 発電量

- 4820 vs 4615（差 205 MWh）。

### 稼働率

- 99.12 vs 98.4。

### 2027 tariff

- 2027 tariff: not found in the corpus (minutes say undecided).
- 2025 年度の単価 14.5 JPY/kWh は参考値であり、2027 年度単価ではありません。
