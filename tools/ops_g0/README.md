# 旧 A0 / G0 独立工具

**已退役。** 此目录保留 G0 工具代码、独立依赖与 `tests/` 下的历史测试。

旧工具包含 Agent SDK 合成 harness、正文脱敏、隔离 Phoenix 和清理验证；这些行为不适用于当前方案。不要将其配置、验收结果或真实模型烟测作为当前接入依据。

当前部署与评估见[运行手册](../../docs/operations/运维后台运行手册.md)及[运行事件与离线评估设计](../../docs/design/运行事件与离线评估设计.md)。

仅验证这套历史工具时，从仓库根执行以下独立入口。它使用合成数据和本机假接收器，不加载应用 `backend/tests/conftest.py` 的禁网夹具，也不执行真实模型烟测：

```powershell
uv run --project tools/ops_g0 --locked python -m unittest discover -s tools/ops_g0/tests -p "test_*.py" -v
```
