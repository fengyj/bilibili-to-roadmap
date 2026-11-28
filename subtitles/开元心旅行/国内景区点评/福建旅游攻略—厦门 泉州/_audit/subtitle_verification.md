# 最终字幕静态证据核对（第一步）

- 视频：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/国内景区点评/福建旅游攻略—厦门 泉州`
- 原报告：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/国内景区点评/福建旅游攻略—厦门 泉州/_audit/subtitle_quality_review.md`
- 最终SRT：`福建旅游攻略—厦门 泉州.srt`
- 核对方法：仅使用本地静态文件（最终SRT、metadata.hotwords、_audit/subtitle.ai-en.srt、_audit/hardsub.srt、_audit/llm/llm_corrections.json、路径标题上下文、同音规则），不访问网络、不做音视频回听。

## 结果统计
- 原报告“较确定错误”统计：2
- 实际可解析条目：2
- 确认错误：1
- 否决误报：0
- 证据不足：1

## 逐项核对
| 报告时间码 | old片段 | candidate | 静态证据 | 结论 | 建议 | 置信度 |
|---|---|---|---|---|---|---|
| 00:08:12,560 | 松动 | 出众 | 匹配SRT: 00:08:12,560 --> 00:08:28,680 (Δ0.00s)；old命中=是；原文片段命中=是；候选支持=hardsub.srt、llm_corrections | 确认错误 | 建议将“松动”更正为“出众”并复核前后句 | 高 |
| 00:08:59,740 | 摆在 | 百丈 | 匹配SRT: 00:08:59,740 --> 00:09:14,340 (Δ0.00s)；old命中=是；原文片段命中=是；候选支持=llm_corrections、同音规则 | 证据不足 | 仅LLM单证据，建议媒体回听/抓帧后再改 | 中 |

## 下一步
- 是否需要媒体核对：需要
- 说明：仅“证据不足”条目建议进入回听/抓帧复核；其余可按静态结论处理。
