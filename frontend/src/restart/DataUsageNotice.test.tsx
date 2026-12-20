import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { RestartWorkspace } from "./RestartWorkspace";

describe("customer and visitor data notice", () => {
  it("shows the visitor notice before any API request and keeps the full explanation available", async () => {
    const fetcher = vi.fn<typeof fetch>();
    const user = userEvent.setup();
    render(<RestartWorkspace publicFetch={fetcher} />);
    const summary = screen.getByRole("complementary", { name: "数据使用简要告知" });
    expect(summary).toHaveTextContent("随机会话");
    expect(summary).toHaveTextContent("安全日志默认保留 30 天");
    expect(fetcher).not.toHaveBeenCalled();
    const footer = screen.getByRole("contentinfo", { name: "数据使用说明入口" });
    await user.click(within(footer).getByText("数据使用说明", { exact: true }));
    expect(within(footer).getByRole("heading", { name: "提问与模型处理" })).toBeVisible();
    expect(footer).toHaveTextContent("不使用设备指纹追踪真实身份");
    expect(footer).toHaveTextContent("不将提问、搜索词或资料正文写入安全日志");
    expect(footer).toHaveTextContent("查看安全日志还须获得独立查看授权");
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("shows account use before registration without adding a consent checkbox or disabling submission", async () => {
    const user = userEvent.setup();
    render(<RestartWorkspace publicFetch={vi.fn<typeof fetch>()} />);
    await user.click(screen.getByRole("button", { name: "客户注册" }));
    expect(screen.getByRole("complementary", { name: "数据使用简要告知" })).toHaveTextContent("注册信息用于建立独立账号及审核单位归属");
    expect(screen.getByRole("button", { name: "注册客户账号" })).toBeEnabled();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.getByRole("contentinfo", { name: "数据使用说明入口" })).toBeInTheDocument();
  });
});
