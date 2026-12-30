import { useEffect, useState } from "react";
import type { AgentAlarmInfo } from "../../store";
import {
  decomposeGameSeconds,
  gameSecondsToRealMs,
  realMsToGameSeconds,
} from "../../utils/game-time";

/** Format a real-time millisecond countdown into a compact label, e.g. "30秒", "5分12秒", "2时15分". */
export function formatAlarmCountdown(realMs: number): string {
  if (realMs <= 0) return "即将";
  const totalSec = Math.floor(realMs / 1000);
  const d = Math.floor(totalSec / 86400);
  const h = Math.floor((totalSec % 86400) / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (d > 0) return `${d}天${h}时`;
  if (h > 0) return `${h}时${m}分`;
  if (m > 0) return `${m}分${s}秒`;
  return `${s}秒`;
}

/** Live countdown hook — ticks once per second ONLY while an alarm is present. */
export function useAlarmDisplay(
  alarm?: AgentAlarmInfo,
): { label: string; title: string; ariaLabel: string } | null {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (!alarm) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [alarm]);

  if (!alarm) return null;

  const elapsedGameSec = realMsToGameSeconds(now - alarm.sampledAt);
  const currentGameSec = alarm.currentGameSeconds + elapsedGameSec;
  const remainingGameSec = alarm.fireAtGameSeconds - currentGameSec;
  const remainingRealMs = gameSecondsToRealMs(remainingGameSec);
  const gt = decomposeGameSeconds(Math.max(0, remainingGameSec));
  const label = formatAlarmCountdown(remainingRealMs);
  const gameRemain =
    gt.day > 0
      ? `${gt.day}天${gt.hours}时${gt.minutes}分`
      : gt.hours > 0
        ? `${gt.hours}时${gt.minutes}分`
        : `${gt.minutes}分`;

  return {
    label,
    title: `闹钟：${alarm.purpose}\n剩余游戏时间：${gameRemain}`,
    ariaLabel: `定时闹钟，${label}后触发：${alarm.purpose}`,
  };
}
