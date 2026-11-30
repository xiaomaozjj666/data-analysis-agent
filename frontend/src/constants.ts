import {
  Activity,
  BarChart3,
  Boxes,
  CalendarClock,
  FileChartColumn,
  FileCheck2,
  FilePlus2,
  FileSpreadsheet,
  Grid3x3,
  Keyboard,
  Languages,
  LineChart,
  MessageSquare,
  Moon,
  Network,
  PieChart,
  ScatterChart,
  Settings2,
  Table2,
} from "lucide-react";
import type {
  ChartIconEntry,
  CommandAction,
  PresetEntry,
  ShortcutGroup,
} from "./types";
import type { Translate } from "./i18n";

const API_URL = (
  import.meta.env.VITE_API_URL ||
  (import.meta.env.PROD ? window.location.origin : "http://127.0.0.1:8000")
).replace(/\/$/, "");
const ACCESS_TOKEN_KEY = "data-desk-access-token";
const THEME_KEY = "data-desk-theme";
const ACTIVE_ANALYSIS_STATES = new Set(["running", "cancelling"]);

// 快捷键帮助面板的内容定义。集中维护，避免散落在多处 JSX。
// 每条快捷键对应一个真实可用的全局或上下文快捷键（见 App 内的 keydown 监听）。
const HELP_SHORTCUTS: ShortcutGroup[] = [
  {
    section: "通用",
    items: [
      { keys: ["⌘", "K"], desc: "打开命令面板" },
      { keys: ["?"], desc: "查看键盘快捷键" },
      { keys: ["⌘", "B"], desc: "展开/收起历史会话侧栏" },
      { keys: ["Esc"], desc: "关闭当前弹层" },
    ],
  },
  {
    section: "分析",
    items: [
      { keys: ["⌘", "Enter"], desc: "生成计划；审阅时批准执行 / 发送追问" },
      { keys: ["⌘", "."], desc: "停止正在运行的分析" },
      { keys: ["T"], desc: "切换亮色 / 暗色主题" },
      { keys: ["1", "2", "3", "4", "5"], desc: "切换 分析 / 数据 / 产物 / 简报核验 / 评论 五个 Tab" },
    ],
  },
];

// 命令面板可执行的动作。每个动作的 run 接收 App 上下文所需的回调。
// 这里只声明静态元数据，动态回调通过 props 注入。标题经 t() 翻译，
// 默认中文与改造前逐字一致；条目顺序保持不变（命令面板分组依赖它）。
function createCommandActions(t: Translate): CommandAction[] {
  return [
    { id: "new-analysis", icon: FilePlus2, title: t("cmd.newAnalysis"), subtitle: t("cmd.newAnalysisSub"), section: "操作" },
    { id: "toggle-theme", icon: Moon, title: t("cmd.toggleTheme"), subtitle: t("cmd.toggleThemeSub"), section: "操作" },
    { id: "open-schedules", icon: CalendarClock, title: t("cmd.openSchedules"), subtitle: t("cmd.openSchedulesSub"), section: "操作" },
    { id: "toggle-language", icon: Languages, title: t("cmd.toggleLanguage"), subtitle: t("cmd.toggleLanguageSub"), section: "操作" },
    { id: "open-settings", icon: Settings2, title: t("cmd.openSettings"), subtitle: t("cmd.openSettingsSub"), section: "操作" },
    { id: "tab-analysis", icon: BarChart3, title: t("cmd.tabAnalysis"), subtitle: t("cmd.tabAnalysisSub"), section: "导航" },
    { id: "tab-data", icon: Table2, title: t("cmd.tabData"), subtitle: t("cmd.tabDataSub"), section: "导航" },
    { id: "tab-artifacts", icon: FileSpreadsheet, title: t("cmd.tabArtifacts"), subtitle: t("cmd.tabArtifactsSub"), section: "导航" },
    { id: "tab-audit", icon: FileCheck2, title: t("cmd.tabAudit"), subtitle: t("cmd.tabAuditSub"), section: "导航" },
    { id: "tab-comments", icon: MessageSquare, title: t("cmd.tabComments"), subtitle: t("cmd.tabCommentsSub"), section: "导航" },
    { id: "show-help", icon: Keyboard, title: t("cmd.showHelp"), subtitle: t("cmd.showHelpSub"), section: "帮助" },
  ];
}

// 简报核验预设起草任务：放在 constants.ts 避免 App.tsx 静态导入 SalesAudit（保持 SalesAudit 懒加载）。
const SALES_BRIEF_TASK = [
  "为当前 CSV 起草简报。只规划一步计算三项全表指标，直接读取原始数据，不清洗、不采样、不做图、不单独写文件。",
  "销售额合计为 sales 求和（单位元，精确到分），销量合计为 quantity 求和（单位件），订单数为 order_id 去重计数（单位笔）。",
  "在最终报告开头添加「## 待核验指标（全表）」这一 Markdown 小节。小节只包含三个独立的指标行，格式为「销售额合计：数字 元」「销量合计：数字 件」「订单数：数字 笔」。数字不带千位分隔符。",
].join("\n");

// Maximum upload size hint for client-side validation. The server enforces the
// real limit (max_upload_bytes); this mirror lets us fail fast in the browser
// instead of uploading 100MB before getting a 422.
const MAX_UPLOAD_BYTES_CLIENT = 200 * 1024 * 1024;

const presets: PresetEntry[] = [
  {
    title: "完整分析",
    detail: "质量、统计与图表",
    icon: FileCheck2,
    task: "对当前数据执行完整分析：检查数据质量，采用保守策略完成必要清洗，进行描述统计和关键关系分析，创建最有解释力的图表，并导出清洗后的数据。",
  },
  {
    title: "关键驱动",
    detail: "相关与回归诊断",
    icon: Network,
    task: "识别核心数值指标之间的关系和潜在驱动因素，完成必要清洗、相关分析和适用的回归分析，并生成关系图表。",
  },
  {
    title: "异常诊断",
    detail: "缺失、离群与分布",
    icon: Activity,
    task: "诊断缺失、重复和异常值，分析主要数值字段的分布与离群点，采用谨慎的清洗方式并创建分布图和箱线图。",
  },
];

// 后端工具名 → 中文短标签。PlanPanel 工具调用时间线用它把 inspect_data
// 这种程序化名字翻译成"检查数据"，让用户看懂 ReAct 内部在做什么。
// 缺失映射时回退到原始工具名，保证新工具上线也不会显示 undefined。
const TOOL_LABELS: Record<string, string> = {
  inspect_data: "检查数据",
  repair_data_format: "修复格式",
  clean_data: "清洗数据",
  transform_data: "派生变换",
  statistical_analysis: "统计分析",
  create_visualization: "生成图表",
  export_data: "导出数据",
  join_datasets: "合并数据",
  query_database: "查询数据库",
  run_python_code: "沙箱计算",
  compute_registered_metrics: "计算登记指标",
};

// React.memo：artifacts 仅在 session 切换或分析完成时变化。memo 让产物
// 列表跳过 task 输入、历史刷新等无关重渲染。onDownload/onPreview 用
// useCallback 稳定身份，否则 memo 失效。
// 根据图表文件名前缀推断图表类型，选择对应的有意义图标。
// 后端 _chart_filename_stem 用中文标签命名（如 "柱状图_1.html"），
// 前端据此匹配 lucide 图标，让用户一眼看出图表类型。
const CHART_ICON_BY_PREFIX: ChartIconEntry[] = [
  { prefix: "柱状图", Icon: BarChart3, label: "柱状图" },
  { prefix: "折线图", Icon: LineChart, label: "折线图" },
  { prefix: "面积图", Icon: LineChart, label: "面积图" },
  { prefix: "散点矩阵", Icon: Grid3x3, label: "散点矩阵" },
  { prefix: "散点图", Icon: ScatterChart, label: "散点图" },
  { prefix: "三维散点", Icon: ScatterChart, label: "三维散点" },
  { prefix: "直方图", Icon: Activity, label: "直方图" },
  { prefix: "箱线图", Icon: Boxes, label: "箱线图" },
  { prefix: "小提琴图", Icon: Boxes, label: "小提琴图" },
  { prefix: "饼图", Icon: PieChart, label: "饼图" },
  { prefix: "相关性热力图", Icon: Grid3x3, label: "相关性热力图" },
  { prefix: "热力图", Icon: Grid3x3, label: "热力图" },
  { prefix: "旭日图", Icon: Network, label: "旭日图" },
  { prefix: "矩形树图", Icon: Network, label: "矩形树图" },
];

// 预览 HTML LRU 缓存上限：每个图表 HTML 完全自包含（含 Plotly.js ~3.5MB），
// 缓存最近 5 个图表的 HTML，重复打开时秒开，避免重新 fetch + 解析。
const PREVIEW_CACHE_MAX = 5;

function pickChartIcon(name = ""): ChartIconEntry {
  for (const entry of CHART_ICON_BY_PREFIX) {
    if (name.startsWith(entry.prefix)) return entry;
  }
  return { prefix: "", Icon: FileChartColumn, label: "图表" };
}

export {
  API_URL,
  ACCESS_TOKEN_KEY,
  THEME_KEY,
  ACTIVE_ANALYSIS_STATES,
  HELP_SHORTCUTS,
  createCommandActions,
  SALES_BRIEF_TASK,
  MAX_UPLOAD_BYTES_CLIENT,
  presets,
  TOOL_LABELS,
  CHART_ICON_BY_PREFIX,
  PREVIEW_CACHE_MAX,
  pickChartIcon,
};
