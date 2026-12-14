import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { VirtuosoMockContext } from "react-virtuoso";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { RuntimeEvent, SandboxStatusPayload, WorkspacePayload } from "../../shared/types";
import { App } from "../App";
import { SandboxPicker } from "./SandboxPicker";
import { ToolCard } from "./tool-card/ToolCard";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function makeStatus(overrides: Partial<SandboxStatusPayload> = {}): SandboxStatusPayload {
  return {
    enabled: false,
    active: false,
    available: true,
    backend: "linux-bwrap",
    requestedBackend: "auto",
    filesystemMode: "workspace_write",
    networkMode: "restricted",
    writablePaths: [],
    platform: "linux",
    shellKind: "bash",
    reason: null,
    errorCode: null,
    ...overrides,
  };
}

describe("SandboxPicker", () => {
  it("displays disabled, active workspace_write, read_only, and unavailable states", () => {
    const onChange = vi.fn().mockResolvedValue(undefined);

    const { rerender } = render(
      <SandboxPicker sandbox={makeStatus()} disabled={false} pending={false} onChange={onChange} />,
    );
    expect(screen.getByRole("button", { name: "Shell 沙箱：沙箱关闭" })).toBeTruthy();

    rerender(
      <SandboxPicker
        sandbox={makeStatus({ enabled: true, active: true, filesystemMode: "workspace_write" })}
        disabled={false}
        pending={false}
        onChange={onChange}
      />,
    );
    expect(screen.getByRole("button", { name: "Shell 沙箱：沙箱保护" })).toBeTruthy();

    rerender(
      <SandboxPicker
        sandbox={makeStatus({ enabled: true, active: true, filesystemMode: "read_only" })}
        disabled={false}
        pending={false}
        onChange={onChange}
      />,
    );
    expect(screen.getByRole("button", { name: "Shell 沙箱：沙箱只读" })).toBeTruthy();

    rerender(
      <SandboxPicker
        sandbox={makeStatus({
          enabled: true,
          active: false,
          available: false,
          backend: null,
          reason: "未安装 bubblewrap (bwrap)",
          errorCode: "SANDBOX_UNAVAILABLE",
        })}
        disabled={false}
        pending={false}
        onChange={onChange}
      />,
    );
    const unavailableBtn = screen.getByRole("button", { name: "Shell 沙箱：沙箱不可用" });
    expect(unavailableBtn).toBeTruthy();
    fireEvent.click(unavailableBtn);
    expect(screen.getByText(/未安装 bubblewrap/)).toBeTruthy();
  });

  it("dispatches sandbox mode and network patches via onChange", () => {
    const onChange = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(
      <SandboxPicker sandbox={makeStatus()} disabled={false} pending={false} onChange={onChange} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Shell 沙箱：沙箱关闭" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "工作区可写（推荐）" }));
    expect(onChange).toHaveBeenCalledWith({ enabled: true, filesystemMode: "workspace_write" });

    rerender(
      <SandboxPicker
        sandbox={makeStatus({ enabled: true, active: true, filesystemMode: "workspace_write", networkMode: "restricted" })}
        disabled={false}
        pending={false}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Shell 沙箱：沙箱保护" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "工作区只读" }));
    expect(onChange).toHaveBeenCalledWith({ enabled: true, filesystemMode: "read_only" });

    fireEvent.click(screen.getByRole("button", { name: "Shell 沙箱：沙箱保护" }));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "允许沙箱出站联网" }));
    expect(onChange).toHaveBeenCalledWith({ networkMode: "allowed" });

    fireEvent.click(screen.getByRole("button", { name: "Shell 沙箱：沙箱保护" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "关闭沙箱" }));
    expect(onChange).toHaveBeenCalledWith({ enabled: false });
  });
});

describe("ToolCard shell sandbox metadata", () => {
  it("shows enforced sandbox backend and modes on bash tool cards", () => {
    render(
      <ToolCard
        defaultCollapsed={false}
        tool={{
          id: "shell-1",
          name: "bash",
          args: { command: "pytest -q" },
          status: "done",
          result: {
            content: [{ type: "text", text: "1 passed" }],
            details: {
              exitCode: 0,
              sandbox: {
                enabled: true,
                enforced: true,
                backend: "linux-bwrap",
                filesystemMode: "read_only",
                networkMode: "restricted",
              },
            },
          },
        }}
      />,
    );
    const meta = screen.getByTestId("shell-sandbox-meta");
    expect(meta.textContent).toContain("linux-bwrap");
    expect(meta.textContent).toContain("只读");
    expect(meta.textContent).toContain("断网");
  });

  it("shows blocked indicator when sandbox preflight refuses execution", () => {
    render(
      <ToolCard
        defaultCollapsed={false}
        tool={{
          id: "shell-2",
          name: "bash",
          args: { command: "echo hi" },
          status: "blocked",
          result: {
            content: [{ type: "text", text: "Shell 沙箱当前不可用" }],
            details: {
              code: "SANDBOX_UNAVAILABLE",
              sandbox: {
                enabled: true,
                enforced: false,
                errorCode: "SANDBOX_UNAVAILABLE",
              },
            },
          },
        }}
      />,
    );
    const meta = screen.getByTestId("shell-sandbox-meta");
    expect(meta.textContent).toContain("已阻止（SANDBOX_UNAVAILABLE）");
  });
});

describe("App shell sandbox RPC integration", () => {
  it("sends sandbox.setConfig from composer and updates on sandbox.changed events", async () => {
    let listener: ((event: RuntimeEvent) => void) | undefined;
    const initialWorkspace: WorkspacePayload = {
      path: "/tmp/project",
      sessionId: "session-sbx",
      model: { id: "m", name: "Model", provider: "test" },
      thinkingLevel: null,
      tools: ["bash", "read"],
      messages: [],
      collaborationMode: "default",
      planState: { phase: "idle", activePlanId: null, latestRevision: null, pendingQuestion: null },
      memory: { enabled: false, userId: "u", projectId: "p" },
      permissionMode: "ask",
      sandbox: makeStatus({ enabled: false, active: false }),
    };

    const requests = vi.fn();
    requests.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "workspace.open") return initialWorkspace;
      if (method === "session.list" || method === "command.list") return [];
      if (method === "sandbox.setConfig") {
        return {
          sessionId: "session-sbx",
          sandbox: makeStatus({
            enabled: Boolean(params?.enabled ?? true),
            active: Boolean(params?.enabled ?? true),
            filesystemMode: (params?.filesystemMode as "workspace_write" | "read_only") ?? "workspace_write",
          }),
        };
      }
      return {};
    });

    window.agent = {
      request: requests,
      onEvent: (cb) => { listener = cb; return () => undefined; },
      onStatus: () => () => undefined,
    };
    window.desktop = {
      chooseWorkspace: async () => null,
      getBootstrap: async () => ({ defaultWorkspace: "/tmp/project", platform: "linux" }),
    };

    render(
      <VirtuosoMockContext.Provider value={{ viewportHeight: 900, itemHeight: 120 }}>
        <App />
      </VirtuosoMockContext.Provider>,
    );

    const trigger = await waitFor(() => {
      const btn = screen.getByRole("button", { name: "Shell 沙箱：沙箱关闭" });
      expect(btn).not.toBeDisabled();
      return btn;
    });
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitemradio", { name: "工作区可写（推荐）" }));

    await waitFor(() => {
      expect(requests).toHaveBeenCalledWith("sandbox.setConfig", {
        enabled: true,
        filesystemMode: "workspace_write",
      });
      expect(screen.getByRole("button", { name: "Shell 沙箱：沙箱保护" })).toBeTruthy();
    });

    act(() => {
      listener?.({
        v: 1,
        type: "event",
        seq: 1,
        timestamp: Date.now(),
        sessionId: "session-sbx",
        runId: null,
        event: {
          type: "sandbox.changed",
          payload: {
            sessionId: "session-sbx",
            sandbox: makeStatus({ enabled: true, active: true, filesystemMode: "read_only" }),
          },
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Shell 沙箱：沙箱只读" })).toBeTruthy();
    });
  });
});
