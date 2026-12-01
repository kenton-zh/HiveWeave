import { useState } from "react";
import { saveTierConfig } from "../../api";
import type { LlmModel, TierConfig } from "../../api";
import { useAppStore } from "../../store";
import { LABEL_CLS, SECTION_TITLE_CLS } from "./styles";

interface Props {
  models: LlmModel[];
  tierConfig: TierConfig;
  onChange: (cfg: TierConfig) => void;
  onSaved: () => void;
}

const SELECT_BASE =
  "w-full px-3 py-2 text-sm bg-g-bg border border-g-border rounded-gm text-g-fg transition-shadow";

const SLOT_SELECT_CLS: Record<string, string> = {
  management: `${SELECT_BASE} focus:border-g-blue/50 focus:ring-2 focus:ring-g-blue/15`,
  qa: `${SELECT_BASE} focus:border-g-purple/50 focus:ring-2 focus:ring-g-purple/15`,
  executor: `${SELECT_BASE} focus:border-g-green/50 focus:ring-2 focus:ring-g-green/15`,
  expert: `${SELECT_BASE} focus:border-g-red/50 focus:ring-2 focus:ring-g-red/15`,
  vision: `${SELECT_BASE} focus:border-g-yellow-vivid/50 focus:ring-2 focus:ring-g-yellow-vivid/15`,
};

function TierCard({
  title,
  subtitle,
  dotCls,
  cardCls,
  selectCls,
  models,
  primary,
  backup,
  onSlot,
}: {
  title: string;
  subtitle: string;
  dotCls: string;
  cardCls: string;
  selectCls: string;
  models: LlmModel[];
  primary: string | null;
  backup: string | null;
  onSlot: (which: "primary" | "backup", value: string) => void;
}) {
  const options = (
    <>
      <option value="">（未设置）</option>
      {models.map((m) => (
        <option key={m.id} value={m.id}>
          {m.name} · {m.modelId}
        </option>
      ))}
    </>
  );
  return (
    <div className={`border rounded-gmLg p-5 shadow-gm-sm ${cardCls}`}>
      <div className="flex items-center gap-2 mb-4">
        <span className={`w-2.5 h-2.5 rounded-full ${dotCls}`} />
        <span className="text-sm font-semibold text-g-fg">{title}</span>
        <span className="text-[11px] text-g-fg-4">{subtitle}</span>
      </div>
      <div className="space-y-4">
        <div>
          <label className={LABEL_CLS}>主用模型</label>
          <select value={primary || ""} onChange={(e) => onSlot("primary", e.target.value)} className={selectCls}>
            {options}
          </select>
        </div>
        <div>
          <label className={LABEL_CLS}>备用模型</label>
          <select value={backup || ""} onChange={(e) => onSlot("backup", e.target.value)} className={selectCls}>
            {options}
          </select>
        </div>
      </div>
    </div>
  );
}

export default function TierSlotSection({ models, tierConfig, onChange, onSaved }: Props) {
  const showToast = useAppStore((s) => s.showToast);
  const [saving, setSaving] = useState(false);

  const setSlot = (slot: keyof TierConfig, value: string) =>
    onChange({ ...tierConfig, [slot]: value || null });

  const handleSave = async () => {
    setSaving(true);
    try {
      await saveTierConfig(tierConfig);
      showToast("层级配置已保存", "success");
      onSaved();
    } catch (err: any) {
      showToast(err.message || "保存失败", "error");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section>
      <div className="flex items-center justify-between mb-4">
        <h3 className={SECTION_TITLE_CLS}>
          <span className="w-1 h-4 rounded-full bg-g-blue shrink-0" />
          层级模型配置
        </h3>
        <button
          onClick={handleSave}
          disabled={saving}
          className="px-3.5 py-1.5 text-sm font-medium bg-g-blue text-white rounded-gm shadow-gm-sm hover:shadow-gm hover:brightness-105 active:scale-[0.97] transition-all disabled:opacity-50"
        >
          {saving ? "保存中..." : "保存配置"}
        </button>
      </div>
      <p className="text-[12px] text-g-fg-3 mb-4 leading-relaxed">
        按岗位难度匹配模型价格：管理层、验收层（QA）、执行层与专家会诊各自支持主用与备用（主用 429 / 5xx 自动切备用）。验收层与专家会诊留空时默认回退管理层，绝不降级到便宜执行层。
      </p>
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
        <TierCard
          title="管理层"
          subtitle="CEO · Coordinator"
          dotCls="bg-g-blue"
          cardCls="border-g-blue/25 bg-g-blue-bg/15"
          selectCls={SLOT_SELECT_CLS.management}
          models={models}
          primary={tierConfig.managementPrimary}
          backup={tierConfig.managementBackup}
          onSlot={(w, v) => setSlot(w === "primary" ? "managementPrimary" : "managementBackup", v)}
        />
        <TierCard
          title="验收层 (QA)"
          subtitle="QA Lead · 测试（空→管理层）"
          dotCls="bg-g-purple"
          cardCls="border-g-purple/25 bg-g-purple/5"
          selectCls={SLOT_SELECT_CLS.qa}
          models={models}
          primary={tierConfig.qaPrimary}
          backup={tierConfig.qaBackup}
          onSlot={(w, v) => setSlot(w === "primary" ? "qaPrimary" : "qaBackup", v)}
        />
        <TierCard
          title="执行层"
          subtitle="Executor（便宜高速主力）"
          dotCls="bg-g-green"
          cardCls="border-g-green/25 bg-g-green-bg/20"
          selectCls={SLOT_SELECT_CLS.executor}
          models={models}
          primary={tierConfig.executorPrimary}
          backup={tierConfig.executorBackup}
          onSlot={(w, v) => setSlot(w === "primary" ? "executorPrimary" : "executorBackup", v)}
        />
        <TierCard
          title="专家会诊"
          subtitle="consult_expert（空→管理层）"
          dotCls="bg-g-red"
          cardCls="border-g-red/25 bg-g-red/5"
          selectCls={SLOT_SELECT_CLS.expert}
          models={models}
          primary={tierConfig.expertPrimary}
          backup={tierConfig.expertBackup}
          onSlot={(w, v) => setSlot(w === "primary" ? "expertPrimary" : "expertBackup", v)}
        />
        <TierCard
          title="多模态模型配置"
          subtitle="可选 · 帮你看图片"
          dotCls="bg-g-yellow-vivid"
          cardCls="border-g-yellow-vivid/25 bg-g-yellow-bg/40"
          selectCls={SLOT_SELECT_CLS.vision}
          models={models}
          primary={tierConfig.visionPrimary}
          backup={tierConfig.visionBackup}
          onSlot={(w, v) => setSlot(w === "primary" ? "visionPrimary" : "visionBackup", v)}
        />
      </div>
    </section>
  );
}
