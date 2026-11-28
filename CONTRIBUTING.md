# 参与贡献

> 这是一个**学习项目**，处于持续优化阶段。欢迎任何形式的贡献：提 Issue、补充文档、
> 修复 Bug、优化提示词与规则映射、分享你所在行业的资质核对经验。

## 如何开始

1. Fork 本仓库并克隆到本地；
2. 按 [docs/TUTORIAL.md](docs/TUTORIAL.md) 跑通示例；
3. 按 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) 部署你自己的本地模型（可选）。

```bash
git checkout -b feat/your-idea
# ... 修改 ...
python -m py_compile *.py scripts/*.py   # 基础语法自检
git commit -m "feat: ..."
```

## 贡献前请注意

- **不要提交任何真实企业数据、证书、密钥或内部文件**（见 [PRIVACY.md](docs/PRIVACY.md)）；
- 新增依赖请同步更新 `requirements.txt`；
- 涉及匹配规则 / 提示词的改动，请在 PR 中说明动机与测试方式；
- 保持代码可读、注释清晰——这是一个供人学习的项目。

## 适合新手的切入点

- 补充某类资质的关键词与别名到 `bid_assistant.py` 的 `CERT_RULES`；
- 为 `build_ledger.py` 增加新的工作表列名兼容；
- 完善文档中的排错案例；
- 给 `pipeline.py` 增加阶段内重试或批量任务。

感谢你的参与！
