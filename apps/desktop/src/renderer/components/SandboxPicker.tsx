import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Globe, Shield, ShieldAlert, ShieldOff } from "lucide-react";
import type {
  SandboxConfigPatch,
  SandboxFilesystemMode,
  SandboxStatusPayload,
} from "../../shared/types";

type SandboxModeChoice = "off" | SandboxFilesystemMode;

const MODE_OPTIONS: {
  id: SandboxModeChoice;
  label: string;
  description: string;
}[] = [
  {
    id: "off",
    label: "关闭沙箱",
    description: "Shell 命令按宿主系统权限运行",
  },
  {
    id: "workspace_write",
    label: "工作区可写（推荐）",
    description: "仅工作区与临时目录可写，屏蔽敏感路径与宿主凭据",
  },
  {
    id: "read_only",
    label: "工作区只读",
    description: "工作区只读、仅临时目录可写，适合只读审查与排查",
  },
];

function SandboxIcon({ sandbox }: { sandbox?: SandboxStatusPayload }) {
  if (!sandbox?.enabled) return <ShieldOff size={14} strokeWidth={1.6} aria-hidden="true" />;
  if (!sandbox.active) return <ShieldAlert size={14} strokeWidth={1.6} aria-hidden="true" />;
  return <Shield size={14} strokeWidth={1.6} aria-hidden="true" />;
}

function resolveTriggerLabel(sandbox?: SandboxStatusPayload): string {
  if (!sandbox?.enabled) return "沙箱关闭";
  if (!sandbox.active) return "沙箱不可用";
  return sandbox.filesystemMode === "read_only" ? "沙箱只读" : "沙箱保护";
}

export function SandboxPicker({
  sandbox,
  disabled,
  pending,
  onChange,
}: {
  sandbox?: SandboxStatusPayload;
  disabled: boolean;
  pending: boolean;
  onChange: (patch: SandboxConfigPatch) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  const selectedMode: SandboxModeChoice = !sandbox?.enabled
    ? "off"
    : sandbox.filesystemMode === "read_only"
      ? "read_only"
      : "workspace_write";
  const networkAllowed = sandbox?.networkMode === "allowed";
  const triggerLabel = resolveTriggerLabel(sandbox);
  const triggerToneClass = !sandbox?.enabled
    ? ""
    : sandbox.active
      ? "sandbox-active"
      : "sandbox-unavailable";

  useEffect(() => {
    if (disabled) setOpen(false);
  }, [disabled]);

  useEffect(() => {
    if (!open) return;
    rootRef.current?.querySelector<HTMLButtonElement>(`[data-sandbox-mode="${selectedMode}"]`)?.focus();
    const closeOutside = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [open, selectedMode]);

  const close = () => {
    setOpen(false);
    buttonRef.current?.focus();
  };

  const backendSummary = sandbox?.active && sandbox.backend
    ? `隔离已生效 · 后端：${sandbox.backend}`
    : sandbox?.enabled && !sandbox.active
      ? `沙箱不可用（执行将被阻止）：${sandbox.reason || sandbox.errorCode || "未知原因"}`
      : sandbox?.available && sandbox.backend
        ? `当前未启用 · 可用后端：${sandbox.backend}`
        : sandbox?.reason
          ? `当前未启用 · ${sandbox.reason}`
          : "操作系统级 Shell 进程隔离";

  return (
    <div className="permission-picker sandbox-picker" ref={rootRef}>
      <button
        ref={buttonRef}
        type="button"
        className={`permission-trigger sandbox-trigger ${triggerToneClass}`.trim()}
        aria-label={`Shell 沙箱：${triggerLabel}`}
        aria-haspopup="menu"
        aria-expanded={open}
        title={backendSummary}
        disabled={disabled || pending}
        onClick={() => setOpen((current) => !current)}
      >
        <SandboxIcon sandbox={sandbox} />
        <span>{pending ? "正在保存…" : triggerLabel}</span>
        <ChevronDown size={13} strokeWidth={1.6} aria-hidden="true" />
      </button>

      {open && (
        <div
          className="permission-menu sandbox-menu"
          role="menu"
          aria-label="Shell 操作系统沙箱"
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              close();
            }
            if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
              event.preventDefault();
              const buttons = Array.from(
                rootRef.current?.querySelectorAll<HTMLButtonElement>(
                  "[role=menuitemradio],[role=menuitemcheckbox]",
                ) ?? [],
              );
              const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
              const next = event.key === "Home"
                ? 0
                : event.key === "End"
                  ? buttons.length - 1
                  : (index + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length;
              buttons[next]?.focus();
            }
          }}
        >
          <div className={`sandbox-menu-status ${sandbox?.enabled && !sandbox.active ? "unavailable" : ""}`.trim()}>
            <span>{backendSummary}</span>
          </div>

          {MODE_OPTIONS.map((option) => (
            <button
              key={option.id}
              type="button"
              role="menuitemradio"
              aria-checked={selectedMode === option.id}
              aria-label={option.label}
              aria-description={option.description}
              data-sandbox-mode={option.id}
              className={selectedMode === option.id ? "selected" : ""}
              disabled={pending}
              onClick={() => {
                close();
                if (selectedMode === option.id) return;
                if (option.id === "off") {
                  void onChange({ enabled: false });
                } else {
                  void onChange({ enabled: true, filesystemMode: option.id });
                }
              }}
            >
              {option.id === "off"
                ? <ShieldOff size={14} strokeWidth={1.6} aria-hidden="true" />
                : <Shield size={14} strokeWidth={1.6} aria-hidden="true" />}
              <span className="permission-copy">
                <strong>{option.label}</strong>
                <small>{option.description}</small>
              </span>
              <span className="permission-check" aria-hidden="true">
                {selectedMode === option.id ? <Check size={14} strokeWidth={1.8} /> : ""}
              </span>
            </button>
          ))}

          <div className="sandbox-menu-divider" role="separator" />

          <button
            type="button"
            role="menuitemcheckbox"
            aria-checked={networkAllowed}
            aria-label="允许沙箱出站联网"
            data-sandbox-network={networkAllowed ? "allowed" : "restricted"}
            className={networkAllowed ? "selected" : ""}
            disabled={pending}
            onClick={() => {
              close();
              void onChange({ networkMode: networkAllowed ? "restricted" : "allowed" });
            }}
          >
            <Globe size={14} strokeWidth={1.6} aria-hidden="true" />
            <span className="permission-copy">
              <strong>允许沙箱出站联网</strong>
              <small>默认断网；开启后仍保持文件系统与凭据隔离</small>
            </span>
            <span className="permission-check" aria-hidden="true">
              {networkAllowed ? <Check size={14} strokeWidth={1.8} /> : ""}
            </span>
          </button>
        </div>
      )}
    </div>
  );
}
