# 接口契约与数据字典（promo_slot_allocator）

## 1. 核心数据对象

### 1.1 用户意图特征（`PromoIntentFeature`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `user_id` | `str` | 非空 | 用户标识 |
| `campaign_stage` | `str` | `preheat` / `peak` / `encore` | 大促阶段先验 |
| `flash_clicks_1h` | `int` | `>= 0` | 近 1 小时秒杀坑位点击数 |
| `coupon_claims_24h` | `int` | `>= 0` | 近 24 小时领券次数 |
| `brand_repeat_orders` | `int` | `>= 0` | 历史复购品牌单数 |
| `organic_browse_depth` | `int` | `>= 0` | 自然浏览深度 |
| `cart_value_cny` | `float` | `>= 0` | 购物车商品总额（元） |
| `channel_logits` | `object` | 4 通道有限实数 | `flash_burst`、`coupon_hunter`、`brand_loyal`、`organic_browse` 原始 logit |

### 1.2 混排候选条目（`CandidateListing`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `sku_id` / `brand_id` / `shop_id` | `str` | 非空 | SKU、品牌与店铺主键 |
| `category` / `tier` | `str` | 非空 | 类目与商家层级（用于毛利规则匹配） |
| `channel` | `str` | `organic` / `sponsored_ad` / `flash_deal` | 候选来源通道 |
| `list_price` / `platform_subsidy` / `landed_cost` | `Decimal` 字符串 | 价格 > 0，其余 >= 0 | 吊牌价、平台补贴与到仓成本 |
| `commission_rate` / `ad_bid_cpm` | `Decimal` 字符串 | `>= 0` | 平台抽佣率与广告千次曝光出价 |
| `predicted_ctr` / `predicted_cvr` | `float` | `[0, 1]` | 模型预估点击率与转化率 |
| `historical_position` / `logged_propensity` | `int` / `float` | `>= 1` / `(0, 1]` | 历史曝光位次与日志采样倾向度 |
| `stock_remaining` / `stock_initial` | `int` | `>= 0` / `>= 1` | 剩余库存与初始活动库存 |
| `countdown_end_iso` | `str` | ISO-8601 UTC | 活动倒计时截止时刻 |

### 1.3 大促坑位策略（`CampaignPolicySpec`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `campaign_id` / `venue_id` | `str` | 活动 ID 与会场 ID |
| `version` | `int` | 单调递增策略版本号 |
| `effective_from` / `effective_to` | `str` | 半开生效时间窗 `[effective_from, effective_to)` |
| `ad_ratio_cap` / `flash_ratio_target` | `float` | 广告占比硬上限与秒杀目标占比 |
| `brand_window_cap` / `shop_window_cap` | `int` | 滚动时间桶内单品牌 / 单店铺最大坑位曝光数 |
| `min_ad_gap` | `int` | 两条商业广告之间的最小非广告间隔坑位数 |
| `urgency_gamma` / `post_deadline_penalty` | `float` | 倒计时紧迫度增益系数与过期后惩罚系数 |
| `policy_hash` | `str` | 策略全字段规范化 SHA-256 前 24 位指纹 |

## 2. SQLite WAL 表结构

- `promo_policies`：按 `(venue_id, campaign_id, version)` 唯一约束存储策略版本、`status`（`active` / `superseded`）与 `policy_hash`。
- `brand_slot_usage`：按 `(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)` 累加实时品牌与店铺坑位曝光数。
- `margin_rule_set_versions`：**只追加**的全站毛利规则版本链。主键 `rule_set_version` 单调递增，`fingerprint` 为规则集规范化 SHA-256（24 位）内容指纹，`rules_json` 固化该版本全量规则；发布只插入新行，永不就地改写历史节点。
- `venue_margin_bindings`：会场到规则版本的绑定指针。`venue_id` 主键（含全局默认 `*`）保证同一会场同一时刻最多一行有效绑定，即“不可能同时挂两套有效底线”；切换在单事务内 `UPSERT`，失败回滚保留上一版。
- `slot_receipts`：按 `receipt_id` 主键与 `request_id` 唯一索引存储每次坑位分配的策略版本、哈希、**毛利规则版本（`margin_rule_set_version`）、规则指纹（`margin_rule_fingerprint`）与规则全量快照（`margin_rule_snapshot_json`）**、降级原因、审计摘要与指标 JSON。
- `receipt_slot_items`：外键关联 `slot_receipts`，逐条记录终排坑位单的 SKU、类目（`category`）、通道、净毛利率、紧迫度倍率与命中规则 ID（`applied_rule_id`）。
- `receipt_guard_blocks`：外键关联 `slot_receipts`，记录被毛利 / 佣金护栏拦截候选的类目、命中规则 ID、全部候选规则（`matched_rule_ids`）与命中规则快照（`rule_snapshot_json`）。

### 2.1 毛利规则版本耦合裁定

| 方案 | 单键锚定回执 / 清旧曲线 | 全站急调成本 | 历史回执溯源 |
| --- | --- | --- | --- |
| 规则编入各会场策略指纹 | 单 `policy_hash` 即可 | 需逐会场换版，切换中途失败会出现跨会场规则代际不一致 | 仅一套版本，溯源简单 |
| **独立规则版本链 + 会场绑定（采纳）** | 回执同时锚定 `policy_hash` 与 `margin_rule_fingerprint` 双键，并内嵌规则快照 | 一次发布追加链节点，绑定指针一次覆盖全站 / 全局 | 回执内嵌不可变规则快照，历史还原无需回放在线版本 |

**裁定依据**：大促中途“全站毛利红线急调”是平台级、跨会场的运营动作，其首要不变量是“全站同一时刻只有一套有效底线、切换失败保留上一版”。独立版本链把规则变更与逐会场策略发布解耦：规则链只追加、绑定指针单事务切换，天然满足单有效底线与失败保留；策略指纹继续只刻画坑位 / 紧迫度行为，避免无关规则调整迫使所有会场策略换版。历史回执通过内嵌的规则全量快照 + 双键指纹完成自包含溯源，消除“两套版本对查”的歧义。

## 3. 错误码规范

| HTTP 状态码 | 错误码 | 触发场景 |
| --- | --- | --- |
| `400` | `INVALID_CANDIDATE` | 候选特征缺失、NaN/Inf、概率越界或非法通道 |
| `400` | `MARGIN_VIOLATION` | 毛利规则配置非法、非有限 Decimal、指纹校验失败，或绑定 / 回滚指向不存在的规则版本 |
| `400` | `SLOT_BUDGET_ERROR` | 坑位预算越界或通道占比和为 0 |
| `404` | `POLICY_NOT_FOUND` | 请求时刻无匹配生效策略 |
| `404` | `RECEIPT_NOT_FOUND` | 指定 `receipt_id` 不存在 |
| `409` | `POLICY_WINDOW_OVERLAP` | 新发布策略与同会场生效策略时间窗重叠 |

## 4. CLI 命令规范

- `python3 -m promo_slot_allocator.cli demo [--db PATH]`：执行峰值会场分配、发布返场 v2 策略并输出全链路 JSON。
- `python3 -m promo_slot_allocator.cli degraded [--db PATH]`：注入极端 logits、重叠策略、负毛利商品与过期秒杀，输出安全降级 JSON。
- `python3 -m promo_slot_allocator.cli publish-policy --input FILE [--supersede] [--db PATH]`：发布策略。
- `python3 -m promo_slot_allocator.cli allocate --input FILE [--db PATH]`：执行单次坑位分配。
- `python3 -m promo_slot_allocator.cli receipts [--venue-id ID] [--limit N] [--db PATH]`：查询落库回执。
- `python3 -m promo_slot_allocator.cli publish-margin-rules --input FILE [--bind-global] [--venue-id ID ...] [--db PATH]`：向毛利规则版本链追加新节点，并可原子绑定全局默认或指定会场。
- `python3 -m promo_slot_allocator.cli bind-margin-rules --venue-id ID --rule-set-version N [--db PATH]`：单事务切换会场规则绑定（失败保留上一版）。
- `python3 -m promo_slot_allocator.cli rollback-margin-rules --venue-id ID --rule-set-version N [--db PATH]`：把会场绑定指针回滚到链上既有版本并立即失效旧缓存。
- `python3 -m promo_slot_allocator.cli margin-rules [--db PATH]`：列出规则版本链与全部会场绑定。

## 5. 毛利规则版本化语义

1. **只追加链**：`publish-margin-rules` 仅插入新版本；内容相同（指纹一致）的发布去重，不产生新版本。历史节点不可变，回滚只移动 `venue_margin_bindings` 指针。
2. **单有效底线**：每个 `venue_id` 绑定表仅一行；解析顺序为“会场显式绑定 → 全局 `*` 默认绑定”。
3. **失败保留上一版**：绑定 / 回滚目标版本不存在或事务内任何语句失败时整体回滚，绑定维持原值。
4. **缓存即时失效**：规则更新或回滚引起绑定指纹变化后，`MarginRuleSetCache` 按 `(venue_id, fingerprint)` 纪元立即驱逐旧指纹全部缓存条目。
5. **回执自包含溯源**：回执头固化规则版本号、指纹与全量规则快照；拦截记录固化类目、命中规则 ID、候选规则集与命中规则快照，规则链后续变更 / 回滚不影响历史还原。
