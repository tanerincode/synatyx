import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "../App";
import type { Task } from "../api/types";

const overview = { totals: { total: 0, active: 0, deprecated: 0, pinned: 0, by_layer: { L1: 0, L2: 0, L3: 0, L4: 0 }, collections: 0, open_tasks: 0 }, collections: [], server: { version: "1", commit: "x", tools: 1 } };
const mkTask = (i: number, status: Task["status"]): Task => ({ id: `t${i}`, title: `Task ${i}`, description: "", status, priority: "medium", project: "p", user_id: "u", assignee: null, created_at: "2026-01-01T00:00:00Z" });

/** 867 tasks "in the database"; the stub answers like the server: one page, exact total, status counts. */
const BY_STATUS = { pending: 400, in_progress: 7, done: 450, cancelled: 10 };
function stub() {
  const seen: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const u = new URL(url, "http://x");
    const path = u.pathname.replace("/dashboard/api", "");
    if (path === "/tasks") {
      seen.push(u);
      const offset = Number(u.searchParams.get("offset") ?? 0);
      const limit = Number(u.searchParams.get("limit") ?? 50);
      const total = u.searchParams.get("status") === "pending" ? 400 : 857;
      const rows = Array.from({ length: Math.min(limit, total - offset) }, (_, i) => mkTask(offset + i, "pending"));
      return new Response(JSON.stringify({ count: rows.length, total, offset, tasks: rows, counts: { by_status: BY_STATUS }, assignees: ["w1"] }));
    }
    return new Response(JSON.stringify(path === "/overview" ? overview : { briefs: [] }));
  }));
  return seen;
}

beforeEach(() => {
  sessionStorage.setItem("synatyx_admin_key", "k");
  window.history.pushState({}, "", "/dashboard/tasks");
});
afterEach(() => vi.unstubAllGlobals());

describe("Tasks page", () => {
  it("asks the server for one page and shows its totals, not the size of the slice", async () => {
    const seen = stub();
    render(<App />);
    expect(await screen.findByText("407 open of 867")).toBeInTheDocument();
    expect(await screen.findByText("Showing 1–50 of 857")).toBeInTheDocument();
    expect(screen.getAllByTestId("task-row")).toHaveLength(50);
    expect(seen).toHaveLength(1);
    expect(seen[0]?.searchParams.get("limit")).toBe("50");
    expect(seen[0]?.searchParams.get("offset")).toBe("0");
    expect(seen[0]?.searchParams.get("status")).toBe("pending,in_progress,done");
  });

  it("pages with the server's offset", async () => {
    const seen = stub();
    render(<App />);
    await screen.findByText("Showing 1–50 of 857");
    await userEvent.click(screen.getByRole("button", { name: "Next ›" }));
    await waitFor(() => expect(seen.at(-1)?.searchParams.get("offset")).toBe("50"));
    expect(await screen.findByText("Showing 51–100 of 857")).toBeInTheDocument();
    expect(window.location.search).toBe("?page=2");
  });

  it("requests each board column on its own and shows +N more", async () => {
    window.history.pushState({}, "", "/dashboard/tasks?view=board");
    const seen = stub();
    render(<App />);
    const pending = await screen.findByRole("region", { name: "Pending" });
    expect(await within(pending).findByText("+350 more")).toBeInTheDocument();
    expect(seen.map((u) => u.searchParams.get("status")).sort()).toEqual(["done", "in_progress", "pending"]);
    expect(seen.every((u) => u.searchParams.get("limit") === "50")).toBe(true);
  });
});
