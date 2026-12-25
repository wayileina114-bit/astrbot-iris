<!-- 请简要说明此 PR 的动机与解决的问题（中英文均可）。 -->
<!-- Briefly describe the motivation for this PR and the problem it solves. -->

### Modifications / 改动点

- <!-- 总结涉及的核心模块与变更内容 -->

- [x] This is NOT a breaking change. / 这不是一个破坏性变更（如包含破坏性变更请取消勾选并说明迁移步骤）。

### Verification / 验证结果

<!-- 请贴出已执行的验证命令与结果，或 UI 改动截图（注意脱敏真实账号与密钥）。 -->

- [ ] `ruff check` / `ruff format --check`（涉及 Python 时）
- [ ] `python -m pytest ...`（针对受影响模块的隔离单测）
- [ ] `node design/sync-tokens.mjs --check`（涉及 `design/tokens.json` 或主题时）
- [ ] `cd dashboard && pnpm run build`（涉及 `dashboard/` 时）
- [ ] `COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs`（涉及 `companion-ui/` 时）

---

### Checklist / 检查清单

- [ ] 未提交任何真实密钥、Token、QQ/群号、私人聊天记录或本机绝对盘符路径。
- [ ] 如为面向用户的定制变更，已同步更新 [`CHANGELOG.md`](./CHANGELOG.md) 或相关中英文档（[`README.md`](./README.md) / [`README.en.md`](./README.en.md)）。
- [ ] 如引入第三方代码或依赖，已同步更新 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) 并确保符合 **AGPL-3.0** 协议（不删除或篡改现有 `LICENSE` 文件）。
- [ ] 如修改来自上游的插件或文件，已按 AGPL-3.0 §5(a) 保留版权声明并注明修改说明与日期。
- [ ] 未包含恶意代码或不必要的依赖变更。
