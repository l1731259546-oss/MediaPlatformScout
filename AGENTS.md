## 编码前的规划
- 按需求生成tickets的时候，默认一个ticket对应一个.py模块，若判断一个ticket内容需要分散在多个.py模块则询问手动审批后再执行
- 编码产生的副产物临时文件统一放在`.scratch/<temp>/`目录下
## 生成代码的时机
- 决定执行前，询问用户是否开始编码
- 每个模块编码流程
  1. 每编码完一个模块后，询问用户是否测试该模块
  2. 若用户同意则测试该模块并把结果展示给用户
  3. 然后询问用户模块是否能验收，若用户不验收则循环：修改、询问是否验收
  4. 若用户验收，才考虑继续编码下一个模块。  
## 编码后
项目文档（AGENTS.md\CONTEXT.md\SPEC.md\各种tickets）
- 若是根据现有参考文档进行编码，编码后应该对参考文档进行复核
- 若是根据非现有参考文档的新需求进行进行编码，编码后应该将项目中的参考文档进行更新
## 编码测试
- 规划每个代码模块时要考虑到能单独冒烟测试，真实触网，真实调用AI模型真实追踪agent 的trace轨迹。冒烟测试前询问用户再执行
- 按顺序编码的时候，每写完一个模块，**若该模块与接入模型有关**，则需要真实触网调模型 + 编造模拟数据输入运行（烟雾测试）：真发模型请求，喂编造的模拟数据，验证生成过程和生成结果没有异常。
    - 该模块与接入模型有关：指的是，该模块有调用模型，或者该模块没有调用模型但是需要依托其他模块调用模型能力测试才能看出过程和结果是否合理。这种情况编码顺序应该放在声明Agent的模块后面。


## Agent skills

### Issue tracker

Issues are tracked as markdown files under `.scratch/<feature>/` in this repo. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the default five labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout — one `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.