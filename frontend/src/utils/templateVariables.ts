export interface TemplateVarItem {
  /** 变量或函数名称（用于展示与搜索） */
  name: string
  /** 点击插入 / 复制的模板片段 */
  insert: string
  /** 简明说明 */
  desc: string
  /** 可选示例输出或用法 */
  example?: string
  /** 可选来源/类型徽标 */
  badge?: string
}

export interface TemplateVarGroup {
  id: string
  label: string
  items: TemplateVarItem[]
}

/** 在输入框 / 文本域当前光标处插入片段（未聚焦时追加到末尾）。 */
export function insertTemplateSnippet(
  el: HTMLTextAreaElement | HTMLInputElement | null | undefined,
  current: string,
  snippet: string,
): { value: string; cursor: number } {
  const text = current ?? ''
  if (!el || typeof el.selectionStart !== 'number' || typeof el.selectionEnd !== 'number') {
    const next = text + snippet
    return { value: next, cursor: next.length }
  }
  const start = el.selectionStart
  const end = el.selectionEnd
  const next = text.slice(0, start) + snippet + text.slice(end)
  return { value: next, cursor: start + snippet.length }
}

/** 模板引擎全局内置函数（在所有 JSON 模板、前置鉴权、观测采集、Webhook、Prompt 中均可用） */
export const TEMPLATE_BUILTIN_GLOBALS: TemplateVarItem[] = [
  { name: 'now(fmt)', insert: "{{ now('%Y-%m-%d %H:%M:%S') }}", desc: '当前本地时间（strftime 格式）', example: '2026-12-07 10:30:00', badge: '函数' },
  { name: 'today(fmt)', insert: "{{ today('%Y-%m-%d') }}", desc: '当天日期快捷函数', example: '2026-12-07', badge: '函数' },
  { name: 'date_offset(days, fmt)', insert: "{{ date_offset(-1, '%Y-%m-%d') }}", desc: '按天偏移日期（-1 昨天，+7 下周）', example: '2026-12-06', badge: '函数' },
  { name: 'month_offset(months, fmt)', insert: "{{ month_offset(-1, '%Y%m') }}", desc: '按月偏移账期/月份（-1 上月，0 本月）', example: '202611', badge: '函数' },
  { name: 'timestamp()', insert: '{{ timestamp() }}', desc: '当前 Unix 秒级时间戳（整数）', example: '1765072481', badge: '函数' },
  { name: 'timestamp_ms()', insert: '{{ timestamp_ms() }}', desc: '当前 Unix 毫秒级时间戳（整数）', example: '1765072481123', badge: '函数' },
  { name: 'uuid()', insert: '{{ uuid() }}', desc: '随机 UUID4 字符串（36 位含连字符）', example: '550e8400-e29b-41d4-a716-446655440000', badge: '函数' },
  { name: 'uuid_hex()', insert: '{{ uuid_hex() }}', desc: '32 位无连字符 UUID（常用于 requestId / traceId）', example: '550e8400e29b41d4a716446655440000', badge: '函数' },
  { name: 'random_int(min, max)', insert: '{{ random_int(100000, 999999) }}', desc: '安全随机整数（闭区间）', example: '482913', badge: '函数' },
  { name: 'random_str(len)', insert: '{{ random_str(16) }}', desc: '安全随机字母数字串（nonce / 流水号，上限 256）', example: 'a8K2mP9xQ1zR4tV7', badge: '函数' },
  { name: "var(name, default)", insert: "{{ var('scene', 'chat') }}", desc: '安全读取请求/环境变量，缺失时返回默认值而不报变量缺失', example: 'chat', badge: '条件' },
  { name: 'has_var(name)', insert: "{{ has_var('db_id') }}", desc: '判断变量是否存在且非空（布尔值）', example: 'true', badge: '条件' },
  { name: 'omit()', insert: "{{ var('db_id') if var('scene') == 'sql' else omit() }}", desc: '条件不满足时在 JSON 请求体中直接剔除该键或元素', badge: '条件' },
  { name: 'when(cond, a, b)', insert: "{{ when(var('is_vip'), 20, 5) }}", desc: '三元条件取值（省略第 3 参时条件为假自动剔除该字段）', example: '20', badge: '条件' },
  { name: 'pick(key, map, def)', insert: "{{ pick(var('tier'), {'vip': 'pro', 'std': 'flash'}, 'flash') }}", desc: '按请求变量查表映射参数值', example: 'pro', badge: '条件' },
]

/** 模板引擎常用过滤器（Jinja2 沙箱内置 + 平台扩展） */
export const TEMPLATE_BUILTIN_FILTERS: TemplateVarItem[] = [
  { name: '| default(val)', insert: "{{ var | default('') }}", desc: '变量缺失或未定义时回退默认值（不会报变量缺失）', badge: '过滤器' },
  { name: '| replace(a, b)', insert: "{{ var | replace(' ', '') }}", desc: '替换子串（如去除空格）', badge: '过滤器' },
  { name: '| trim / upper / lower', insert: '{{ var | trim | lower }}', desc: '去首尾空白 / 转大写 / 转小写（可管道串联）', badge: '过滤器' },
  { name: '| md5', insert: '{{ var | md5 }}', desc: '32 位小写 MD5 哈希（UTF-8）', badge: '加密' },
  { name: '| sha1', insert: '{{ var | sha1 }}', desc: '40 位小写 SHA-1 哈希（UTF-8）', badge: '加密' },
  { name: '| sha256', insert: '{{ var | sha256 }}', desc: '64 位小写 SHA-256 哈希（UTF-8）', badge: '加密' },
  { name: '| hmac_sha256(key)', insert: '{{ payload | hmac_sha256(app_secret) }}', desc: 'HMAC-SHA256 十六进制签名（接口验签常用）', badge: '签名' },
  { name: '| hmac_sha256_b64(key)', insert: '{{ payload | hmac_sha256_b64(app_secret) }}', desc: 'HMAC-SHA256 Base64 签名', badge: '签名' },
  { name: '| base64 / base64_decode', insert: '{{ var | base64 }}', desc: 'Base64 编解码（别名 base64_encode）', badge: '编码' },
  { name: '| url_encode / url_decode', insert: '{{ var | url_encode }}', desc: 'URL 百分号编解码（适合拼接查询参数）', badge: '编码' },
  { name: '| json_encode / json_decode', insert: '{{ obj | json_encode }}', desc: 'JSON 序列化（保留中文）/ 反序列化为对象', badge: 'JSON' },
  { name: '| safe_json_decode', insert: '{{ raw | safe_json_decode }}', desc: '容错 JSON 解析（非 JSON 或畸形返回 null，适合响应提取模板）', badge: 'JSON' },
  { name: '| regex_search / findall', insert: "{{ text | regex_search('<answer>([\\\\s\\\\S]*?)</answer>', 1) }}", desc: '安全正则提取首个匹配分组 / 全部匹配列表 / regex_replace 替换', badge: '正则' },
  { name: '| length / join', insert: "{{ list_var | join(',') }}", desc: '取集合或字符串长度 / 用分隔符拼接数组', badge: '集合' },
]

/** 执行环境：主对话请求模板（请求头 / 请求体 / Cookie）运行时内置变量 */
export const ENV_RUNTIME_VARS: TemplateVarItem[] = [
  { name: 'query', insert: '{{query}}', desc: '当前轮用户提问（动态多轮由模拟器生成）', badge: '核心' },
  { name: 'session_id', insert: '{{session_id}}', desc: '会话 ID（服务端返回或客户端自动生成）', badge: '会话' },
  { name: 'history', insert: '{{history}}', desc: '历史消息数组 [{role, content}]（整值占位保留原类型）', badge: '核心' },
  { name: 'history_text', insert: '{{history_text}}', desc: '历史消息拼接后的纯文本', badge: '核心' },
  { name: 'turn', insert: '{{turn}}', desc: '当前轮次序号（从 1 开始的整数）', badge: '核心' },
  { name: 'timestamp_iso', insert: '{{timestamp_iso}}', desc: '当前请求时间（ISO 8601，如 2026-12-07T10:30:00.123）', badge: '核心' },
  { name: 'timestamp_s', insert: '{{timestamp_s}}', desc: '当前 Unix 秒级时间戳（整数）', badge: '时间' },
  { name: 'timestamp_ms', insert: '{{timestamp_ms}}', desc: '当前 Unix 毫秒级时间戳（整数）', badge: '时间' },
  { name: 'date', insert: '{{date}}', desc: '当前日期 YYYY-MM-DD', example: '2026-12-07', badge: '时间' },
  { name: 'datetime', insert: '{{datetime}}', desc: '当前日期时间 YYYY-MM-DD HH:MM:SS', badge: '时间' },
  { name: 'request_id', insert: '{{request_id}}', desc: '本轮请求唯一 UUID4（适合 X-Request-Id / msgId）', badge: '请求' },
  { name: 'request_id_hex', insert: '{{request_id_hex}}', desc: '32 位无连字符唯一请求 ID', badge: '请求' },
  { name: 'env_code', insert: '{{env_code}}', desc: '当前执行环境编码', badge: '环境' },
  { name: 'env_name', insert: '{{env_name}}', desc: '当前执行环境名称', badge: '环境' },
  { name: 'history_count', insert: '{{history_count}}', desc: '已完成历史对话轮数（首轮为 0）', badge: '轮次' },
  { name: 'is_first_turn', insert: '{{is_first_turn}}', desc: '是否首轮请求（布尔值 true / false）', badge: '轮次' },
  { name: 'prev_query', insert: '{{prev_query}}', desc: '上一轮用户提问文本（首轮为空）', badge: '上下文' },
  { name: 'prev_answer', insert: '{{prev_answer}}', desc: '上一轮助手回复文本（首轮为空）', badge: '上下文' },
  { name: 'request_variables', insert: '{{request_variables}}', desc: '当前用例传入的全部请求变量字典', badge: '上下文' },
]

/** 执行环境：前置钩子 / 多步鉴权流水线可用内置变量 */
export const ENV_PREHOOK_RUNTIME_VARS: TemplateVarItem[] = [
  { name: 'timestamp_iso', insert: '{{timestamp_iso}}', desc: '当前 ISO 8601 时间字符串', badge: '时间' },
  { name: 'timestamp_s', insert: '{{timestamp_s}}', desc: '当前 Unix 秒级时间戳（常用于接口签名）', badge: '时间' },
  { name: 'timestamp_ms', insert: '{{timestamp_ms}}', desc: '当前 Unix 毫秒级时间戳', badge: '时间' },
  { name: 'date', insert: '{{date}}', desc: '当前日期 YYYY-MM-DD', badge: '时间' },
  { name: 'datetime', insert: '{{datetime}}', desc: '当前日期时间 YYYY-MM-DD HH:MM:SS', badge: '时间' },
  { name: 'request_id', insert: '{{request_id}}', desc: '本次鉴权调用唯一 UUID4', badge: '请求' },
  { name: 'request_id_hex', insert: '{{request_id_hex}}', desc: '32 位无连字符唯一 ID', badge: '请求' },
  { name: 'env_code', insert: '{{env_code}}', desc: '当前执行环境编码', badge: '环境' },
  { name: 'env_name', insert: '{{env_name}}', desc: '当前执行环境名称', badge: '环境' },
]

/** 执行环境：底座绑定参数（telemetry_binding）配置说明 */
export const TELEMETRY_BINDING_GROUPS: TemplateVarGroup[] = [
  {
    id: 'builtin',
    label: '平台内置控制字段',
    items: [
      {
        name: 'sync_enabled',
        insert: '"sync_enabled": true',
        desc: '是否在单条执行结束后立即执行低超时同步采集（阶段 A），默认 true',
        badge: '开关',
      },
      {
        name: 'async_enabled',
        insert: '"async_enabled": true',
        desc: '是否启用后台异步明细回填（阶段 B，按重试退避拉取完整节点/SQL/思考链）',
        badge: '开关',
      },
      {
        name: 'hook_variables',
        insert: '"hook_variables": {"tenant": "default"}',
        desc: '异步阶段透传的固定标量变量（系统已自动透传 conversation_id / conversationId）',
        badge: '透传',
      },
    ],
  },
  {
    id: 'custom',
    label: '自定义业务字段（供底座引用）',
    items: [
      {
        name: 'agent_code',
        insert: '"agent_code": "bill-qa-v2"',
        desc: '自定义业务标识：在观测底座的采集管线配置中可通过 {{ binding.agent_code }} 引用',
        badge: '自定义',
      },
      {
        name: 'app_id / workspace',
        insert: '"app_id": "app-001"',
        desc: '任意自定义键值对均可透传给绑定底座（底座中用 {{ binding.app_id }} 读取），便于多环境复用同一底座',
        badge: '自定义',
      },
      {
        name: '完整示例 JSON',
        insert: JSON.stringify(
          {
            agent_code: 'bill-qa-v2',
            sync_enabled: true,
            async_enabled: true,
          },
          null,
          2,
        ),
        desc: '一键填充标准底座绑定参数示例（含敏感键名的值会自动脱敏）',
        badge: '模板',
      },
    ],
  },
]

/** 外部观测底座：采集管线配置（collector_config）可用变量 */
export const TELEMETRY_COLLECTOR_VARS: TemplateVarItem[] = [
  { name: 'session_id', insert: '{{session_id}}', desc: '本次执行最终会话 ID', badge: '核心' },
  { name: 'conversation_id', insert: '{{conversation_id}}', desc: '会话 ID 别名（同步与异步阶段均自动注入）', badge: '会话' },
  { name: 'conversationId', insert: '{{conversationId}}', desc: '驼峰会话 ID 别名（适配常见 Agent 网关）', badge: '会话' },
  { name: 'binding.agent_code', insert: '{{binding.agent_code}}', desc: '引用当前环境「底座绑定参数」中的任意字段（binding.<key>）', badge: '绑定参数' },
  { name: 'execution_id', insert: '{{execution_id}}', desc: '平台执行记录 ID（整数）', badge: '执行' },
  { name: 'trace_uid', insert: '{{trace_uid}}', desc: '平台调用链唯一 UID', badge: '执行' },
  { name: 'project_id', insert: '{{project_id}}', desc: '当前项目 ID', badge: '执行' },
  { name: 'execution_started_ms', insert: '{{execution_started_ms}}', desc: '执行开始时间（Unix 毫秒时间戳）', badge: '时间窗' },
  { name: 'execution_finished_ms', insert: '{{execution_finished_ms}}', desc: '执行结束时间（Unix 毫秒时间戳）', badge: '时间窗' },
  { name: 'execution_started_s', insert: '{{execution_started_s}}', desc: '执行开始时间（Unix 秒时间戳）', badge: '时间窗' },
  { name: 'execution_finished_s', insert: '{{execution_finished_s}}', desc: '执行结束时间（Unix 秒时间戳）', badge: '时间窗' },
  { name: 'execution_started_iso', insert: '{{execution_started_iso}}', desc: '执行开始时间（ISO 8601 字符串）', badge: '时间窗' },
  { name: 'execution_finished_iso', insert: '{{execution_finished_iso}}', desc: '执行结束时间（ISO 8601 字符串）', badge: '时间窗' },
  { name: '用例 / 前置变量', insert: '{{userid}}', desc: '用例 request_variables、前置钩子提取变量及 binding.hook_variables 均可直接引用', badge: '上下文' },
]

/** Prompt 资产各模板类型的可用变量 */
export const PROMPT_TYPE_VARS: Record<string, TemplateVarItem[]> = {
  USER_SIMULATOR: [
    { name: 'persona_description', insert: '{{persona_description}}', desc: '模拟用户人设与语气描述', badge: '核心' },
    { name: 'user_goal', insert: '{{user_goal}}', desc: '本次多轮对话的用户核心诉求', badge: '核心' },
    { name: 'hidden_context', insert: '{{hidden_context}}', desc: '当前已触发或待释放的隐藏背景信息', badge: '核心' },
    { name: 'chat_history', insert: '{{chat_history}}', desc: '截至当前轮次的完整对话历史文本', badge: '核心' },
    { name: 'current_turn', insert: '{{current_turn}}', desc: '当前轮次序号（从 1 开始）', badge: '轮次' },
    { name: 'max_turns', insert: '{{max_turns}}', desc: '最大允许对话轮数', badge: '轮次' },
    { name: 'remaining_turns', insert: '{{remaining_turns}}', desc: '剩余可用轮数（max_turns - current_turn）', badge: '轮次' },
    { name: 'is_first_turn', insert: '{{is_first_turn}}', desc: '是否为第一轮（true / false）', badge: '轮次' },
    { name: 'is_last_turn', insert: '{{is_last_turn}}', desc: '是否为最后一轮（true / false）', badge: '轮次' },
    { name: 'last_assistant_reply', insert: '{{last_assistant_reply}}', desc: '被测系统上一轮的回复内容', badge: '上下文' },
    { name: 'initial_query', insert: '{{initial_query}}', desc: '用例初始提问', badge: '用例' },
    { name: 'case_name', insert: '{{case_name}}', desc: '当前测试用例名称', badge: '用例' },
    { name: 'case_code', insert: '{{case_code}}', desc: '当前测试用例编码', badge: '用例' },
    { name: 'case_tags', insert: '{{case_tags}}', desc: '用例标签列表（顿号分隔）', badge: '用例' },
  ],
  LLM_JUDGE: [
    { name: 'chat_history', insert: '{{chat_history}}', desc: '完整对话记录文本（已脱敏）', badge: '核心' },
    { name: 'expected_answer', insert: '{{expected_answer}}', desc: '预期答案、期望口径与关键校验点汇总', badge: '核心' },
    { name: 'raw_db_data', insert: '{{raw_db_data}}', desc: '各轮采集到的白盒取数明细 JSON', badge: '白盒' },
    { name: 'case_type', insert: '{{case_type}}', desc: '用例类型（SINGLE / STATIC_MULTI / DYNAMIC_MULTI）', badge: '用例' },
    { name: 'actual_turns', insert: '{{actual_turns}}', desc: '实际执行的对话轮数', badge: '轮次' },
    { name: 'max_turns', insert: '{{max_turns}}', desc: '最大对话轮数上限', badge: '轮次' },
    { name: 'termination_status', insert: '{{termination_status}}', desc: '对话终止状态（COMPLETED / GOAL_ACHIEVED / MAX_TURNS_EXCEEDED 等）', badge: '状态' },
    { name: 'first_query', insert: '{{first_query}}', desc: '首轮用户提问文本', badge: '上下文' },
    { name: 'final_answer', insert: '{{final_answer}}', desc: '被测系统最后一轮最终回复', badge: '上下文' },
    { name: 'user_goal', insert: '{{user_goal}}', desc: '用户测试目标（动态多轮场景）', badge: '用例' },
    { name: 'persona_description', insert: '{{persona_description}}', desc: '用户人设描述', badge: '用例' },
    { name: 'request_variables', insert: '{{request_variables}}', desc: '用例请求变量 JSON（如账期、客户号等上下文）', badge: '用例' },
    { name: 'case_name', insert: '{{case_name}}', desc: '测试用例名称', badge: '用例' },
    { name: 'case_code', insert: '{{case_code}}', desc: '测试用例编码', badge: '用例' },
    { name: 'case_tags', insert: '{{case_tags}}', desc: '测试用例标签（顿号分隔）', badge: '用例' },
  ],
  CASE_AUTHOR: [
    { name: 'user_request', insert: '{{user_request}}', desc: '用户输入的自然语言编写需求', badge: '核心' },
    { name: 'mode', insert: '{{mode}}', desc: '编写模式（CREATE 新建 / EDIT 改写）', badge: '核心' },
    { name: 'count', insert: '{{count}}', desc: '期望生成的用例条数', badge: '核心' },
    { name: 'calibers', insert: '{{calibers}}', desc: '命中的业务口径资产上下文', badge: '资产' },
    { name: 'similar_cases', insert: '{{similar_cases}}', desc: '检索到的相似历史用例摘要', badge: '资产' },
    { name: 'capabilities', insert: '{{capabilities}}', desc: '系统可用取数能力清单（自动附加于扩展段）', badge: '资产' },
  ],
  SELF_CHECK: [
    { name: 'case_name', insert: '{{case_name}}', desc: '测试用例名称', badge: '用例' },
    { name: 'case_code', insert: '{{case_code}}', desc: '测试用例编码', badge: '用例' },
    { name: 'case_type', insert: '{{case_type}}', desc: '用例类型（SINGLE / STATIC_MULTI / DYNAMIC_MULTI）', badge: '用例' },
    { name: 'first_query', insert: '{{first_query}}', desc: '首轮用户提问', badge: '核心' },
    { name: 'final_answer', insert: '{{final_answer}}', desc: '被测系统最后一轮回答', badge: '核心' },
    { name: 'chat_history', insert: '{{chat_history}}', desc: '完整对话历史文本', badge: '核心' },
    { name: 'expected_answer', insert: '{{expected_answer}}', desc: '期望答案与口径要点', badge: '核心' },
    { name: 'judge_total_score', insert: '{{judge_total_score}}', desc: '裁判综合得分', badge: '评分' },
    { name: 'pass_threshold', insert: '{{pass_threshold}}', desc: '及格阈值分数', badge: '评分' },
    { name: 'judge_error_tags', insert: '{{judge_error_tags}}', desc: '裁判标记的错误标签汇总', badge: '评分' },
    { name: 'judge_reasons', insert: '{{judge_reasons}}', desc: '各裁判与事实核验的扣分理由详情', badge: '评分' },
    { name: 'rule_failures', insert: '{{rule_failures}}', desc: '规则硬校验未通过项说明', badge: '校验' },
    { name: 'termination_status', insert: '{{termination_status}}', desc: '对话终止状态', badge: '状态' },
    { name: 'actual_turns', insert: '{{actual_turns}}', desc: '实际对话轮数', badge: '轮次' },
    { name: 'max_turns', insert: '{{max_turns}}', desc: '最大允许轮数', badge: '轮次' },
  ],
}

/** 沙盒模式到模板类型的映射 */
export function promptVarsForType(typeOrMode: string | null | undefined): TemplateVarItem[] {
  if (!typeOrMode) return []
  const normalized =
    typeOrMode === 'SIMULATOR'
      ? 'USER_SIMULATOR'
      : typeOrMode === 'JUDGE'
        ? 'LLM_JUDGE'
        : typeOrMode
  return PROMPT_TYPE_VARS[normalized] ?? []
}

/** 通知中心 Webhook 通道模板（headers / body_template）可用变量 */
export const WEBHOOK_TEMPLATE_GROUPS: TemplateVarGroup[] = [
  {
    id: 'event',
    label: '事件字段（event.*）',
    items: [
      { name: 'event.title', insert: '{{event.title}}', desc: '通知标题', badge: '事件' },
      { name: 'event.message', insert: '{{event.message}}', desc: '通知正文内容', badge: '事件' },
      { name: 'event.event_type', insert: '{{event.event_type}}', desc: '事件类型编码（如 task.finished）', badge: '事件' },
      { name: 'event.level', insert: '{{event.level}}', desc: '事件级别（info / success / warning / error）', badge: '事件' },
      { name: 'event.category', insert: '{{event.category}}', desc: '事件分类', badge: '事件' },
      { name: 'event.event_uid', insert: '{{event.event_uid}}', desc: '事件全局唯一 UID', badge: '事件' },
      { name: 'event.created_at', insert: '{{event.created_at}}', desc: '事件产生时间（ISO 8601）', badge: '时间' },
      { name: 'event.project_code', insert: '{{event.project_code}}', desc: '所属项目编码', badge: '项目' },
      { name: 'event.project_id', insert: '{{event.project_id}}', desc: '所属项目 ID', badge: '项目' },
      { name: 'event.stage', insert: '{{event.stage}}', desc: '项目阶段（DEV / QA）', badge: '项目' },
      { name: 'event.resource_type', insert: '{{event.resource_type}}', desc: '关联资源类型', badge: '资源' },
      { name: 'event.resource_id', insert: '{{event.resource_id}}', desc: '关联资源 ID', badge: '资源' },
      { name: 'event.actor_username', insert: '{{event.actor_username}}', desc: '触发事件的操作人账号', badge: '操作人' },
      { name: 'event.payload', insert: '{{event.payload | json_encode}}', desc: '事件扩展数据对象（可用 event.payload.<key>）', badge: '扩展' },
    ],
  },
  {
    id: 'recipient',
    label: '接收人与 Agent 提示',
    items: [
      { name: 'recipient.username', insert: '{{recipient.username}}', desc: '接收人账号', badge: '接收人' },
      { name: 'recipient.display_name', insert: '{{recipient.display_name}}', desc: '接收人显示名', badge: '接收人' },
      { name: 'recipient.user_id', insert: '{{recipient.user_id}}', desc: '接收人用户 ID', badge: '接收人' },
      { name: 'agent_hint', insert: '{{agent_hint | json_encode}}', desc: '自动诊断/操作建议对象（可用 agent_hint.<key>）', badge: '建议' },
    ],
  },
  {
    id: 'globals',
    label: '内置函数',
    items: TEMPLATE_BUILTIN_GLOBALS,
  },
  {
    id: 'filters',
    label: '过滤器',
    items: TEMPLATE_BUILTIN_FILTERS,
  },
]

export const TEMPLATE_GLOBAL_NAMES = new Set([
  'now',
  'today',
  'date_offset',
  'month_offset',
  'timestamp',
  'timestamp_ms',
  'uuid',
  'uuid_hex',
  'random_int',
  'random_str',
  'var',
  'has_var',
  'omit',
  'when',
  'pick',
  'range',
])

const _JINJA_KEYWORDS = new Set([
  'true',
  'false',
  'none',
  'null',
  'and',
  'or',
  'not',
  'in',
  'is',
  'if',
  'else',
  'elif',
  'endif',
  'for',
  'endfor',
  'defined',
  'undefined',
])

/** 从单段模板文本中识别引用的变量名（支持 {{ var | filter }}，自动排除内置函数与关键字）。 */
export function extractTemplateVarNames(text: string): string[] {
  if (!text) return []
  const names: string[] = []
  const blockPattern = /\{\{([\s\S]*?)\}\}/g
  let blockMatch: RegExpExecArray | null
  while ((blockMatch = blockPattern.exec(text))) {
    // 去掉字符串字面量与管道过滤器右侧，仅提取表达式中引用的标识符
    const expr = blockMatch[1].replace(/'[^']*'|"[^"]*"/g, ' ')
    const head = expr.split('|')[0] ?? ''
    const identPattern = /\b([A-Za-z_][A-Za-z0-9_]*)\b/g
    let identMatch: RegExpExecArray | null
    while ((identMatch = identPattern.exec(head))) {
      const name = identMatch[1]
      const nextChar = head[identMatch.index + name.length]
      if (
        nextChar === '(' ||
        TEMPLATE_GLOBAL_NAMES.has(name) ||
        _JINJA_KEYWORDS.has(name.toLowerCase())
      ) {
        continue
      }
      if (!names.includes(name)) names.push(name)
    }
  }
  return names
}

/** 字段提取器（JSONPath / 条件规则）语法说明与可插入 Demo */
export const EXTRACTOR_SYNTAX_GROUPS: TemplateVarGroup[] = [
  {
    id: 'fields',
    label: '支持提取的字段 (7)',
    items: [
      { name: 'final_answer', insert: '"final_answer": "$.data.answer"', desc: '最终回答文本（用于答案评测与对话展示；流式未命中默认回退聚合文本）', badge: '核心' },
      { name: 'session_id', insert: '"session_id": "$.data.session_id"', desc: '服务端返回的会话 ID（服务端返回模式下用于多轮续传）', badge: '会话' },
      { name: 'intent', insert: '"intent": "$.data.intent"', desc: '意图识别结果（白盒展示与规则校验）', badge: '白盒' },
      { name: 'generated_sql', insert: '"generated_sql": "$.data.generated_sql"', desc: '被测系统生成的 SQL / 查询语句', badge: '白盒' },
      { name: 'api_params', insert: '"api_params": "$.data.api_params"', desc: '工具或下游接口入参对象', badge: '白盒' },
      { name: 'raw_db_data', insert: '"raw_db_data": "$.data.raw_db_data"', desc: '白盒取数原始明细数据（供裁判核验与规则比对）', badge: '白盒' },
      { name: 'tool_calls', insert: '"tool_calls": "$.data.tool_calls"', desc: '工具调用轨迹列表', badge: '白盒' },
    ],
  },
  {
    id: 'jsonpath',
    label: 'JSONPath 语法',
    items: [
      { name: '$.data.answer', insert: '"$.data.answer"', desc: '点号层级取值：从响应根对象逐层定位字段', example: '{"data":{"answer":"ok"}}', badge: '基础' },
      { name: '$..answer', insert: '"$..answer"', desc: '双点递归查找：忽略中间层级，扫描任意深度的同名字段', badge: '递归' },
      { name: "$..[?(@.type=='chart')]", insert: "\"$..[?(@.type=='chart')]\"", desc: '条件过滤（jsonpath-ng ext）：按节点属性筛选目标对象', badge: '过滤' },
      { name: '$._frames', insert: '"$._frames"', desc: 'SSE 流式场景内置根节点：按到达顺序保存的全部解析帧（最多 300 帧）', badge: 'SSE' },
      { name: '$._content', insert: '"$._content"', desc: 'SSE 流式场景内置根节点：已拼接的完整聚合文本', badge: 'SSE' },
    ],
  },
  {
    id: 'rules',
    label: '条件规则字段',
    items: [
      { name: 'rules', insert: '"rules": []', desc: '规则数组，按顺序求值，首个产出非空值的规则生效（if / elif / else 语义）', badge: '必填' },
      { name: 'path', insert: '"path": "$..[?(@.type==\'text\')]"', desc: '定位表达式（支持 jsonpath-ng ext 过滤与 $.. 递归）', badge: '规则' },
      { name: 'occurrence', insert: '"occurrence": "last"', desc: '多命中选择策略："first"（默认）| "last" | 0 起始下标整数', badge: '规则' },
      { name: 'take', insert: '"take": ["$.message", "$..message"]', desc: '在命中节点上按序尝试的相对路径，取首个非空值', badge: '取值' },
      { name: 'take_join', insert: '"take_join": {"fields": ["$.title", "$.detail", "parent::$.remark"], "separator": "\\n"}', desc: '多字段拼接取值；带 parent:: 前缀可读取最近父级对象字段', badge: '拼接' },
      { name: 'take_parent', insert: '"take_parent": ["$.message"]', desc: '兜底读取命中节点最近 dict 祖先上的相对路径', badge: '上级' },
      { name: 'parse_json', insert: '"parse_json": ["$._frames[*].data", "$.data"]', desc: '求值前先把内嵌 JSON 字符串解码为对象，便于继续路径过滤', badge: '解码' },
      { name: 'aggregate', insert: '"aggregate": {\n  "group_by": ["$.part_id"],\n  "modes": [{"op": "append", "value": ["$.content"]}]\n}', desc: '多帧有状态聚合：支持过滤、按组 snapshot 覆盖或 append 累加', badge: '聚合' },
      { name: 'template', insert: '"template": "{% for f in _frames %}{{ f.content }}{% endfor %}"', desc: '万能 Jinja2 沙箱提取模板（配合 safe_json_decode / regex_* 应对任意非标结构）', badge: '模板' },
      { name: 'fallback_content', insert: '"fallback_content": true', desc: '全部规则未命中时是否回退到流式聚合文本（默认 true）', badge: '兜底' },
      { name: 'legacy_fallback', insert: '"legacy_fallback": false', desc: '仅对 final_answer 生效：是否继续尝试内置常见路径兜底（默认 false）', badge: '兜底' },
    ],
  },
  {
    id: 'demos',
    label: '完整 Demo',
    items: [
      {
        name: '嵌套 JSON 字符串 + 内层 event 过滤拼接 Demo',
        insert: JSON.stringify(
          {
            final_answer: {
              parse_json: ['$._frames[*].data', '$.data'],
              rules: [
                {
                  id: 'nested-answer-and-json',
                  path: '$._frames[*].data',
                  aggregate: {
                    modes: [
                      {
                        when: { path: '$.event', in: ['answer', 'json'] },
                        op: 'append',
                        value: ['$.content'],
                      },
                    ],
                    separator: '',
                  },
                },
              ],
              fallback_content: false,
            },
          },
          null,
          2,
        ),
        desc: '适用于 {"data":"{\\"event\\":\\"answer\\",\\"content\\":\\"分片\\"}"}：先解码 data 再过滤 event=answer/json 拼接分片',
        badge: '推荐',
      },
      {
        name: 'part_id 快照/增量累加 + 过滤 user 回显 Demo',
        insert: JSON.stringify(
          {
            final_answer: {
              rules: [
                {
                  id: 'part-snapshot-and-delta',
                  path: '$._frames[*]',
                  aggregate: {
                    group_by: [
                      '$.payload.part.part_id',
                      '$.payload.part.id',
                      '$.payload.part_id',
                    ],
                    exclude: [
                      { path: '$.payload.role', equals: 'user' },
                      { path: '$.payload.part.role', equals: 'user' },
                      { path: '$.role', equals: 'user' },
                    ],
                    correlation: {
                      id: [
                        '$.payload.info.id',
                        '$.payload.part.message_id',
                        '$.payload.message_id',
                      ],
                      role: ['$.payload.info.role', '$.payload.role'],
                      exclude_roles: ['user'],
                    },
                    modes: [
                      {
                        when: {
                          path: '$.payload.type',
                          in: ['message.part.update', 'message.part.updated'],
                        },
                        op: 'snapshot',
                        value: ['$.payload.part.text', '$.part.text'],
                      },
                      {
                        when: { path: '$.payload.type', equals: 'message.part.delta' },
                        op: 'append',
                        value: ['$.payload.delta', '$.payload.part.delta', '$.delta'],
                      },
                    ],
                    separator: '',
                  },
                },
              ],
              fallback_content: false,
            },
          },
          null,
          2,
        ),
        desc: '支持 message.part.update 按 part_id 累计快照覆盖、message.part.delta 增量累加，并过滤 role=user 回显',
        badge: '推荐',
      },
      {
        name: 'Jinja2 万能模板提取 Demo（非标结构兜底）',
        insert: JSON.stringify(
          {
            final_answer: {
              template:
                "{%- for f in _frames -%}{%- set d = f.data | safe_json_decode -%}{%- if d is mapping and d.event in ['answer', 'json'] -%}{{- d.content -}}{%- endif -%}{%- endfor -%}",
              output: 'text',
              fallback_content: true,
            },
          },
          null,
          2,
        ),
        desc: '复用沙箱 Jinja2 逻辑应对任意复杂响应格式（支持 safe_json_decode / regex_search / output=json）',
        badge: '扩展',
      },
      {
        name: '标准非流式 JSONPath 完整 Demo',
        insert: JSON.stringify(
          {
            final_answer: '$.data.answer',
            session_id: '$.data.session_id',
            intent: '$.data.intent',
            generated_sql: '$.data.generated_sql',
            api_params: '$.data.api_params',
            raw_db_data: '$.data.raw_db_data',
            tool_calls: '$.data.tool_calls',
          },
          null,
          2,
        ),
        desc: '适用于标准 JSON 响应，直接按路径抽取回答、会话与白盒字段',
        badge: 'Demo',
      },
      {
        name: 'SSE 流式条件规则 Demo（if / else）',
        insert: JSON.stringify(
          {
            final_answer: {
              rules: [
                {
                  id: 'last-chart-msg',
                  path: "$..[?(@.type=='chart')]",
                  occurrence: 'last',
                  take: ['$.message', '$..text'],
                  take_parent: ['$.summary'],
                },
                {
                  id: 'else-last-content',
                  path: '$..content',
                  occurrence: 'last',
                },
              ],
              fallback_content: true,
              legacy_fallback: false,
            },
            session_id: '$..session_id',
          },
          null,
          2,
        ),
        desc: '按流式到达顺序优先取最后一条 chart 帧的 message，未命中则回退最后一个 content 或聚合文本',
        badge: 'Demo',
      },
      {
        name: '多字段跨层级拼接（take_join）Demo',
        insert: JSON.stringify(
          {
            final_answer: {
              rules: [
                {
                  id: 'join-answer-and-remark',
                  path: "$..[?(@.type=='result')]",
                  occurrence: 'last',
                  take_join: {
                    fields: ['$.message', '$..detail', 'parent::$.remark'],
                    separator: '\n',
                  },
                },
              ],
              fallback_content: true,
            },
          },
          null,
          2,
        ),
        desc: '把命中节点的多个非空字段及父级对象字段按换行拼接为最终回答',
        badge: 'Demo',
      },
    ],
  },
]

/** 构造执行环境动态变量分组（运行时 + 当前环境变量 + 前置钩子提取 + 内置函数 + 过滤器） */
export function buildEnvTemplateGroups(options: {
  envVarKeys?: string[]
  prehookVarKeys?: string[]
  mode?: 'request' | 'prehook'
}): TemplateVarGroup[] {
  const mode = options.mode ?? 'request'
  const groups: TemplateVarGroup[] = [
    {
      id: 'runtime',
      label: mode === 'prehook' ? '前置内置变量' : '运行时变量',
      items: mode === 'prehook' ? ENV_PREHOOK_RUNTIME_VARS : ENV_RUNTIME_VARS,
    },
  ]

  const dynamicItems: TemplateVarItem[] = []
  for (const key of options.envVarKeys ?? []) {
    if (!key) continue
    dynamicItems.push({
      name: key,
      insert: `{{${key}}}`,
      desc: '当前环境已配置的环境变量',
      badge: '环境变量',
    })
  }
  for (const key of options.prehookVarKeys ?? []) {
    if (!key) continue
    dynamicItems.push({
      name: key,
      insert: `{{${key}}}`,
      desc: '前置接口 / 鉴权流水线提取的动态变量',
      badge: '前置钩子',
    })
  }
  if (dynamicItems.length) {
    groups.push({
      id: 'context',
      label: `当前环境与钩子 (${dynamicItems.length})`,
      items: dynamicItems,
    })
  }

  groups.push(
    { id: 'globals', label: '内置函数', items: TEMPLATE_BUILTIN_GLOBALS },
    { id: 'filters', label: '过滤器', items: TEMPLATE_BUILTIN_FILTERS },
  )
  if (mode === 'request') {
    groups.push({
      id: 'body_demos',
      label: '条件传参 Demo',
      items: [
        {
          name: 'JSON 内条件增删参数 Demo（when / omit / var）',
          insert: JSON.stringify(
            {
              query: '{{query}}',
              session_id: '{{session_id}}',
              mode: "{{ var('scene', 'chat') }}",
              db_id: "{{ when(var('scene') == 'sql', var('db_id')) }}",
              top_k: "{{ when(var('is_vip'), 20, 5) }}",
              enable_rag: "{{ var('scene', 'chat') == 'rag' }}",
            },
            null,
            2,
          ),
          desc: '保持标准 JSON 结构：scene=sql 才传 db_id（否则自动剔除），top_k/enable_rag 保留整数与布尔原类型',
          badge: 'Demo',
        },
        {
          name: '整段 Jinja2 动态请求体 Demo（if / elif / else）',
          insert: `{
  "query": {{ query | json_encode }},
  "session_id": {{ session_id | json_encode }}
  {%- if var('scene') == 'sql' -%}
  , "mode": "text2sql", "db_id": {{ var('db_id', 'default') | json_encode }}
  {%- elif var('is_vip') -%}
  , "model": "pro", "top_k": 20
  {%- else -%}
  , "model": "flash", "top_k": 5
  {%- endif -%}
}`,
          desc: '根据请求变量切换整套不同键集合（保存后按模板语法校验并渲染为 JSON）',
          badge: 'Demo',
        },
      ],
    })
  }
  return groups
}

/** 构造 Prompt 模板变量分组 */
export function buildPromptTemplateGroups(typeOrMode: string | null | undefined): TemplateVarGroup[] {
  const promptVars = promptVarsForType(typeOrMode)
  const groups: TemplateVarGroup[] = []
  if (promptVars.length) {
    groups.push({ id: 'prompt', label: '模板变量', items: promptVars })
  }
  groups.push(
    { id: 'globals', label: '内置函数', items: TEMPLATE_BUILTIN_GLOBALS },
    { id: 'filters', label: '过滤器', items: TEMPLATE_BUILTIN_FILTERS },
  )
  return groups
}

/** 构造外部观测底座采集管线变量分组 */
export function buildTelemetryCollectorGroups(): TemplateVarGroup[] {
  return [
    { id: 'collector', label: '采集上下文变量', items: TELEMETRY_COLLECTOR_VARS },
    { id: 'globals', label: '内置函数', items: TEMPLATE_BUILTIN_GLOBALS },
    { id: 'filters', label: '过滤器', items: TEMPLATE_BUILTIN_FILTERS },
  ]
}
