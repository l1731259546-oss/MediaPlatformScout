我要写一个Agent工具
##agent工具功能 
 自动通过浏览器收集设计平台的作品筛选汇总给用户 
##agent工具执行任务的逻辑 
 1. 工具开始执行前用户手动以交互式 CLI 问卷的方式输入参数：指定要联网搜索的作品平台（必填）、需要抓取的作品数量（必填）、作者、作品主题、风格、色调、出现在作品中的实体（实体指的是视觉能识别出的物体）、作品发布时间段
2. agent在浏览器抓取方案用这个 https://github.com/jackwener/OpenCLI
    - 平台范围定为 Pinterest + 小红书，其他平台按需用 skill`opencli-adapter-author` 现场适配
3. 项目技术框架使用langchain的deepagent`.trae\skills\how-to-coding-langchain-deep-agent`
4. 以多Agent协作的方式执行任务，主控Agent（Orchestrator Agent）下有两个suagent：采集Agent（Collector Agent）和负责评审筛选所抓取信息的评审Agent（Reviewer Agent）。
    - 所有Agent的记忆使用deepagent虚拟文件系统
    - 结构用SubAgent (Dictionary-based)参考https://docs.langchain.com/oss/python/deepagents/subagents
    - 采集Agent（Collector Agent）与主控Agent（Orchestrator Agent）的交互的方式：批量收集完信息放在deepagent虚拟文件系统，返回给主控Agent（Orchestrator Agent）的是所收集信息索引以此防止过量的上下文负面影响推理
    - 采集Agent（Collector Agent）安装关于opencli的skills，所涉及的Skill文件夹用户会手动导入
    - review不限次数，但每次review开始之前都要征得用户同意才能开始，用户不同意则跳过Review。通过deepagent的Human-in-the-loop中间件实现。
        1. deepagent中间键触发后用户先选"进行筛选\不进行筛选"
        2. 若用户选了"进行筛选"，就接着填入"补充筛选条件"然后拼接"抓取参数"作为筛选条件
        3. 若用户选择跳过筛选条件,则默认只有"抓取参数"作为筛选条件
    - 整个多Agent协同交互需要设置loop刹车以防止过度无效飞轮
5. 根据输出给用户的结果以HTML形式，被抓取的作品无论有没有通过Review筛选都予以展示，没通过筛选的得多个不合格理由
6. 模型
    - 项目的所有关于模型的提示词放在同一个代码模块
    - 所有Agent调用的模型所需要的都从.env加载，用户会手动填写
7. 项目运行的时候要通过langfuse监控每一步轨迹用于debug调试，写一个本地UI方便自托管并本地看trace
8. 抓取的每个作品项都要记录下作品的唯一标识（平台 + 平台内 ID）落盘
    - 每次抓取前都要校验是否已抓取过该作品项
        - 单次运行项目中多轮情况，记忆每一轮已经抓取过的作品，每次抓取前校验避免重复抓取浪费tokens
        - 重新运行时，则仅校验不干涉执行抓取



