"""老库（Oracle SGZ2）归档与镜像 ETL。

设计要点（方案 §4.8）：
- `legacy_row`：通用行镜像，按 (source_table, source_rowid) 幂等，payload 存 JSON；
- `legacy_blob`：BLOB 旁路表，按内容 sha256 去重校验，storage 字段决定落 db / oss / fs；
- `legacy_etl_state`：断点表，记录每表已处理到的 ROWID 与累计计数。

三者合起来保证：**可重入**（重复跑同批次不产生重复行）、**可断点续传**
（中断后从 last_rowid 继续）、**可分批**（ROWID keyset 分页，不依赖业务主键）。
"""
