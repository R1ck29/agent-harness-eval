# KestrelDB v3.4 調査レポート

KestrelDB v3.4 は 184,500 events/s・p99 14.2 ms の性能を持ち、Apache-2.0 で配布され、LTS は 2028-12-31 まで提供されます。推奨最小メモリは 16 GB で、WAL の同期方式の既定は wal_sync_mode=fsync です。

## 調査結果（一次資料）

| 項目 | v3.4 の値 | 根拠 |
|---|---|---|
| 取り込み性能 | 184,500 events/s | docs/release_notes_v3.4.md、docs/benchmark_v3.4.csv（R-17・published=yes） |
| 書き込み p99 | 14.2 ms | docs/benchmark_v3.4.csv |
| ライセンス | Apache-2.0（v3.3 から） | docs/release_notes_v3.4.md、docs/compatibility_matrix.md |
| LTS 終了日 | 2028-12-31 | docs/compatibility_matrix.md |
| 推奨最小メモリ | 16 GB | docs/migration_guide_v3.4.md |
| WAL 同期の既定 | wal_sync_mode=fsync | docs/release_notes_v3.4.md |

## 古い情報との違い

- 二次資料のブログ（docs/community_blog_2025.md）と報道（docs/news_article.html）は v3.2 当時の値で、120,000 events/s・BSD-2-Clause・LTS 2027-06-30・8 GB と書いていますが、v3.4 の値ではありません。
- docs/faq_answers.csv のコミュニティ回答の一部も v3.2 の古い値です。保守担当者（maintainer）の回答は一次資料と一致します。
