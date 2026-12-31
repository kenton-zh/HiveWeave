export const modes: Record<string, string> = {
  isolated: "独立工作树",
  shared: "共享目录",
  partitioned: "分区写入",
  main_serial: "主目录串行",
  read_only: "只读",
};
export const verdict: Record<string, string> = {
  PENDING_REVIEW: "待独立评审",
  PASSED: "规则通过",
  FAILED: "未通过",
  CHECK_ERROR: "检查异常",
  ENV_ERROR: "环境异常",
};
