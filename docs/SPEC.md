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
- `L2_NEIGHBOR`：实时流失效或超期时，读取同一 `config_hash` 下近邻股道在 `<= 600s` 内的有效缓存，并先通过两道借用门限再做基线偏移校准。
- `L3_BASELINE`：近邻缓存缺失、全部未通过门限或借用被关闭时，回退至 `configs/depot_baseline_stats.json` 中对应股道或 `DEFAULT` 段场历史基线。
- `OOD_REJECTED`：传感器读数出现非有限数、越界物理值或高能量偏离时触发显式拒判并记录原因。

### 3.1 邻道借用资格门限（何时借用）

- **TTL 新鲜度门限**：邻道样本决策龄期必须满足 `0 <= age <= neighbor_ttl_sec`，重启后从持久化缓存恢复的样本同样接受此门限检查。
- **邻道自基线门限**（`neighbor_baseline_gate_z`，默认 `2.5`）：任一通道 `|邻道观测 - 邻道基线| / 邻道标准差` 超限时，判定该邻道自身已偏离历史分布，拒绝借用，避免把异常读数经校准放大。
- **股道间基线差门限**（`neighbor_offset_gate_z`，默认 `4.0`）：任一通道 `|邻道基线 - 目标股道基线| / 目标股道标准差` 超限时，判定两条股道基线差异过大、映射不可信，拒绝借用。
- **总开关**（`enable_neighbor_borrow`，默认 `true`）：关闭后跳过邻道检索，直接进入 `L3_BASELINE`，`outage_reason` 标记为 `neighbor_borrow_disabled`。
- 门限拒绝时 `outage_reason` 标记为 `neighbor_gate_rejected`，每个候选股道的拒绝原因通过 `neighbor_candidates[].rejection_reasons` 逐条返回；多个合格邻道中取 `observed_ts` 最新者，无需等待全部邻道到齐。

### 3.2 邻道读数校准（怎样校准）

- 采用逐通道基线偏移加收缩的映射公式：`目标估计 = 目标股道基线 + calibration_shrink * (邻道观测 - 邻道基线)`，`calibration_shrink` 默认 `1.0` 且被钳制在 `[0, 1]`。
- 校准仅平移相对残差，不直接采用邻道原始读数，防止“邻道基线差得多，直接取新读数放大偏差”。
- `MuxResolutionResult.calibration` 返回 `method`、`raw_source_track_id`、`selected_track_id`、`shrink`、各通道基线偏移量与候选龄期；原始读数保留在 `neighbor_candidates` 中便于审计。

### 3.3 乱序补报防护与缓存生命周期

- 同 `(config_hash, track_id)` 的缓存写入执行单调时间戳门卫：`observed_ts <= 已缓存时间戳` 的迟到补报一律拒绝并累加 `stale_write_rejected_count`，实时帧以 `stale_sample_dropped=true` 标注，旧样本不能挤掉同股道新样本。
- 邻道缓存持久化于 SQLite `depot_telemetry_cache` 表（主键含 `config_hash`）。服务重启后，当前激活契约哈希下未过期的缓存自动恢复并可继续出帧；TTL 在读取时判定，过期样本仅拒绝借用而不污染特征。
- 契约升版或回切产生新 `config_hash` 后，内存与持久化层中其它哈希的旧版缓存立即清除；重启后的进程只加载激活哈希的行，旧版缓存无法进入新特征帧。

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
