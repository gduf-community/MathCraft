# DeepEval Agent 轨迹评估调研

> 状态：官方文档调研，项目接入待实现。调研日期：2026-12-11。以下示例改写自官方文档，未安装或运行 DeepEval，实际接口以选定版本为准。

## 核心发现

- 轨迹评估以一次任务的完整有序 trace 为单位，覆盖已采集的计划、模型调用、工具和子 Agent；端到端评估关注最终输入输出，组件评估关注单个 span。三种范围可以组合，轨迹评估必须先采集 trace。[轨迹评估](https://deepeval.com/docs/evaluation-trajectory-based-llm-evals)、[追踪](https://deepeval.com/docs/evaluation-llm-tracing)
- `TaskCompletionMetric` 判断任务完成，`StepEfficiencyMetric` 判断多余步骤，`PlanAdherenceMetric` 判断执行是否遵循计划，`PlanQualityMetric` 判断计划质量；工具选择和参数正确性属于组件级指标。[指标介绍](https://deepeval.com/docs/metrics-introduction)
- 计划遵循指标依赖 trace 中可提取的计划；官方说明无计划时默认得 1，因此满分不能单独证明计划被遵循。[Plan Adherence](https://deepeval.com/docs/metrics-plan-adherence)
- `TaskCompletionMetric` 默认使用 LLM 裁判，也支持其他评估模式；评分及原因依赖所选模式和可见数据，跨运行比较应固定模式。[Task Completion](https://deepeval.com/docs/metrics-task-completion)

## 官方同步示例的最小改写

以下展示数据集、追踪和轨迹指标的连接方式；内部函数也需按实际工作流埋点，否则 trace 不会自动包含未采集的步骤。真实接入时替换占位实现，并配置可用的裁判模型。[轨迹评估示例](https://deepeval.com/docs/evaluation-trajectory-based-llm-evals)

```python
from deepeval.dataset import EvaluationDataset, Golden
from deepeval.evaluate import AsyncConfig
from deepeval.metrics import TaskCompletionMetric
from deepeval.tracing import observe, update_current_trace


@observe()
def agent(query: str) -> str:
    answer = "待接入实际 Agent"
    update_current_trace(input=query, output=answer)
    return answer


dataset = EvaluationDataset(goldens=[Golden(input="整理一道题的解题思路")])
for golden in dataset.evals_iterator(
    metrics=[TaskCompletionMetric()],
    async_config=AsyncConfig(run_async=False),
):
    agent(golden.input)
```

官方异步示例使用 `asyncio.create_task(...)` 后调用 `dataset.evaluate(task)`；不要把同步示例直接当作异步调用模板。[轨迹评估](https://deepeval.com/docs/evaluation-trajectory-based-llm-evals)

## 待实现与验证

1. 选定并固定 DeepEval 版本，核对上述接口、裁判模型配置和运行成本；本次未验证兼容性。
2. 梳理 MathCraft 实际 Agent、工具和检索调用边界，设计 span 及敏感数据脱敏策略，验证 trace 包含必要的步骤和输入输出。
3. 准备脱敏的代表性任务与人工判定基准，比较任务完成、效率和必要的组件指标；先验证计划是否可见，再解释计划遵循分数。按项目测试隔离要求评估接入和自动化方式。
