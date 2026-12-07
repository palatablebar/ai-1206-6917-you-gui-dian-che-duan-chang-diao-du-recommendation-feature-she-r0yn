# 契约与接口规范 (`tram_depot_feats`)

## 1. 联锁特征跨代契约 (`v1` / `v2` / `v3`)

| 版本 | 关键输入字段 | 转换规则 | 规范输出字段 |
|---|---|---|---|
| `v1` | `turnout_position` (`0/1/2`), `aspect_signal` (`R/Y/G`), `speed_limit_kph` | 映射离散位姿与信号严重度；缺失轴计差补 `0.0` | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |
| `v2` | `turnout_position` (`NORMAL/REVERSE/MID`), `aspect_signal` (`STOP/CAUTION/PROCEED/SHUNT`), `speed_band` | 按规范编码映射严重度并对齐速度分箱 | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |
| `v3` | 全量规范字段 + `shunt_mode` + `axle_counter_delta` + `config_hash` | 校验 `config_hash` 并直接执行分箱与归一化 | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |

## 2. 特征时间戳与车号规范

- 车号 `tram_id` 执行 NFKC 规范化与零宽字符清理，保留原始前导零字符串（如 `"0042"` 不转换为整数）。
- 决策时刻 `decision_ts` 与事件时刻 `event_ts` 统一解析为 UTC 时间戳，严格满足 `event_ts <= decision_ts`。
- 禁止传入特征聚合的未来标签字段：`future_on_time_rate`、`realized_punctuality_label`、`next_departure_delay_sec`、`post_dispatch_on_time`。

## 3. 信号断流三级兜底与 OOD 门限

- `L1_LIVE`：信号流在线、心跳延迟 `<= 90s` 且通过物理界限与马氏能量阈值检测（`ood_energy <= 16.0`）。
- `L2_NEIGHBOR`：实时流失效或超期时，读取同一 `config_hash` 下近邻股道在 `<= 600s` 内的有效缓存。
- `L3_BASELINE`：近邻缓存缺失或失效时，回退至 `configs/depot_baseline_stats.json` 中对应股道或 `DEFAULT` 段场历史基线。
- `OOD_REJECTED`：传感器读数出现非有限数、越界物理值或高能量偏离时触发显式拒判并记录原因。

## 4. HTTP API 端点

- `GET /healthz`：健康探针与当前激活契约版本摘要。
- `GET /api/contract/active`：查询当前激活契约版本、`config_hash` 与血缘 DAG。
- `POST /api/contract/upgrade`：携带 `expected_version` 升级契约并广播失效下游缓存。
- `POST /api/contract/rollback`：携带 `expected_version` 回切至指定历史版本。
- `POST /api/features/frame`：组装单趟电车调度特征帧。
- `POST /api/features/batch`：对多趟电车变长序列执行掩码隔离动态拼批组装。
- `POST /api/stats/welford/fit`：按指定截止时间戳拟合历史 Welford 统计量。
- `POST /api/drift/evaluate`：运行离线 PSI 漂移与断流率评估。
- `GET /api/audit/ledger`：查询哈希链台账与完整性校验结果。
- `POST /api/audit/export`：原子 `os.replace` 导出台账 JSON 快照。
