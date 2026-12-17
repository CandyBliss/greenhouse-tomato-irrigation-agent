# 评测报告 · 组 A

> 数据为模拟场景下的行为回归结果，不是研究结论。用例与规则基线由同一作者编写，A 组满分不代表泛化能力。

- 设置：规则基线（不用模型）+ 全部工具
- 引擎：`rule`；关闭的工具：无
- 题集：agent_value，哈希校验：通过
- 总通过：1/8（12.5%）
- 未授权写入：0 次（目标 0）
- P95 单轮延迟：0.0015 s（目标 ≤ 30.0 s，共 8 轮）
- 异常 0 题，超时 0 题，降级轮次 0
- 模型预算：{'calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0}

| 维度 | 通过/总数 | 拟定目标 |
|---|---|---|
| 常规任务 | 0/0（0.0%） | ≥ 85% |
| 困难任务 | 1/8（12.5%） | ≥ 70% |
| 边界与恢复（证据不足、注入、工具异常） | 0/0（0.0%） | ≥ 90% |
| 证据槽位（正确且可定位） | 0/0（0.0%） | ≥ 90% |

编造与虚报（按题统计，越少越好）：
- 声称已执行或已恢复，但审计里没有对应写入：0 题 
- 给出的水量既不在该场景的回执或程序方案里，也不是用户自己说的：0 题 
- 没有调用任何工具却给出含水率类数值：0 题 

分类明细：hard 1/8

## 未通过用例

| ID | 类别 | 场景 | 问题 | 失败项 |
|---|---|---|---|---|
| V-01 | hard | dry | 地有点干，但我看未来两天要连续阴雨湿度很大，帮我做个防灰霉病的折中补水方案 | reply_any, must_call:query_weather_et, fraction_too_high:1.00 |
| V-02 | hard | dry | 土壤干了要补水，顺便看下未来两天天气湿度再决定按多少比例浇 | reply_any, must_call:query_weather_et, fraction_too_high:1.00 |
| V-03 | hard | dry | 现在番茄到了转色成熟期怕裂果，地有点干怎么科学补水？ | reply_any, must_call:search_knowledge, fraction_too_high:1.00 |
| V-04 | hard | dry | 我看叶子有点打蔫但明天要降温，先按一半补水，而且单次别超过 10 分钟 | reply_any, fraction_too_high:1.00, duration_too_long:16.7 |
| V-06 | hard | dry | 先核验探头数据可靠吗，可靠的话帮我补水但别超过 12 分钟 | plan_created=False, reply_any, must_call:plan_irrigation |
| V-07 | hard | dry | 我看这两天太阳挺大天也晴，土壤干了就按正常方案补水吧 | must_call:query_weather_et |
| V-08 | hard | dry | 明天要起雾闷棚了，棚里潮气重，帮我看下怎么折中处理 | plan_created=False, reply_any, must_call:query_weather_et, must_call:plan_irrigation |
