import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";

const overview = {
  totals: { total: 12, active: 10, deprecated: 2, pinned: 1, by_layer: { L1: 1, L2: 3, L3: 5, L4: 1 }, collections: 3, open_tasks: 4 },
  collections: [
    { collection: "ctx_kai", slug: "kai", is_user_global: false, total: 4, active: 3, deprecated: 1, pinned: 0, by_layer: { L1: 1, L2: 1, L3: 1, L4: 0 } },
    { collection: "ctx_synatyx", slug: "synatyx", is_user_global: false, total: 7, active: 6, deprecated: 1, pinned: 1, by_layer: { L1: 0, L2: 2, L3: 4, L4: 0 } },
    { collection: "ctx_users", slug: "users", is_user_global: true, total: 1, active: 1, deprecated: 0, pinned: 0, by_layer: { L1: 0, L2: 0, L3: 0, L4: 1 } },
  ],
  server: { version: "0.14.0", commit: "f4e76a7", tools: 46 },
};
const fixtures: Record<string, unknown> = {
  "/overview": overview,
  "/briefs": { briefs: [{ id: "b1", slug: "x", title: "Fix the thing", project: "synatyx", assignee: "w2", status: "blocked", version: 1, user_id: "tom", updated_at: "2026-10-19T10:00:00Z", last_report: { text: "waiting on #22", agent: "w2", at: "2026-10-19T10:00:00Z" } }] },
  "/users": { count: 2, users: [{ user_id: "tanertombas", total: 9, collections: 2 }, { user_id: "tombastaner", total: 4, collections: 1 }], approximate_collections: [] },
  "/tasks": { count: 0, total: 0, offset: 0, tasks: [], counts: { by_status: {} }, assignees: [] },
  "/usage": { days: 30, totals: { calls: 1, input_tokens: 1, output_tokens: 1, embedding_tokens: 1000, embedding_cost_usd: 0.02 }, by_tool: [], by_project: [], by_day: [] },
  "/skills": { skills: [] },
  "/hygiene": { collection: "ctx_synatyx", generated_at: "", expiring_7d: 0, deprecated: 0, pending_hard_delete: 0, protected: 0, duplicates: [], stale: [] },
};

beforeEach(() => {
  window.history.pushState({}, "", "/dashboard/");
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const path = new URL(url, "http://x").pathname.replace("/dashboard/api", "");
    return new Response(JSON.stringify(fixtures[path] ?? {}), { status: path in fixtures ? 200 : 404 });
  }));
});
afterEach(() => vi.unstubAllGlobals());

/** How many times the dashboard asked the server for this endpoint. */
const calls = (path: string): number =>
  (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(([u]) => new URL(String(u), "http://x").pathname === `/dashboard/api${path}`).length;

describe("App", () => {
  it("asks for the admin key first and keeps it in session storage", async () => {
    render(<App />);
    const input = screen.getByLabelText("Admin key");
    await userEvent.type(input, "secret");
    await userEvent.click(screen.getByRole("button", { name: "Open dashboard" }));
    expect(sessionStorage.getItem("synatyx_admin_key")).toBe("secret");
    expect(await screen.findByRole("heading", { name: "Overview", level: 1 })).toBeInTheDocument();
  });

  it("renders the shell and overview from the API", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    render(<App />);
    const nav = screen.getByRole("complementary", { name: "Main navigation" });
    for (const label of ["Overview", "Memories", "Graph", "Briefs", "Tasks", "Skills", "Code index", "Usage", "Hygiene"]) {
      expect(within(nav).getByRole("link", { name: new RegExp(label) })).toBeInTheDocument();
    }
    expect(await screen.findByTitle("server version · commit")).toHaveTextContent("v0.14.0 · f4e76a7");
    expect(await within(nav).findByText("1 blocked")).toBeInTheDocument();
    expect(await screen.findByText("Blocked brief · Fix the thing")).toBeInTheDocument();
  });

  it("puts the project in the URL and navigates with it", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    render(<App />);
    const sw = await screen.findByTestId("project-switcher");
    await userEvent.click(within(sw).getByRole("button"));
    await userEvent.click(await within(sw).findByRole("option", { name: /synatyx/ }));
    await waitFor(() => expect(window.location.search).toBe("?project=synatyx"));
    await userEvent.click(within(screen.getByRole("complementary", { name: "Main navigation" })).getByRole("link", { name: /Tasks/ }));
    await waitFor(() => expect(window.location.pathname + window.location.search).toBe("/dashboard/tasks?project=synatyx"));
    expect(await screen.findByRole("heading", { name: "Tasks", level: 1 })).toBeInTheDocument();
  });

  it("opens the command palette with ⌘K and jumps to a page", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    render(<App />);
    await screen.findByTitle("server version · commit");
    await userEvent.keyboard("{Meta>}k{/Meta}");
    const input = await screen.findByRole("textbox", { name: "Command" });
    await userEvent.type(input, "usage{Enter}");
    await waitFor(() => expect(window.location.pathname).toBe("/dashboard/usage"));
  });

  it("shares the shell overview and briefs: Memories and the palette fetch neither again", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    window.history.pushState({}, "", "/dashboard/memories");
    render(<App />);
    await waitFor(() => expect(calls("/items")).toBe(1));
    await userEvent.keyboard("{Meta>}k{/Meta}");
    await screen.findByRole("textbox", { name: "Command" });
    expect(await screen.findByText("Fix the thing")).toBeInTheDocument();
    expect(calls("/overview")).toBe(1);
    expect(calls("/briefs")).toBe(1);
  });

  it("has no Stale-only filter or row tag on Memories, and links to Hygiene instead", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    window.history.pushState({}, "", "/dashboard/memories?project=synatyx&user=tom");
    render(<App />);
    await screen.findByRole("heading", { name: "Memories", level: 1 });
    expect(screen.queryByLabelText("Stale only")).not.toBeInTheDocument();
    expect(screen.queryByText("possibly stale")).not.toBeInTheDocument();
    const link = await screen.findByRole("link", { name: /Possibly stale memories/ });
    expect(link.getAttribute("href")).toBe("/dashboard/hygiene?project=synatyx&user=tom");
    expect(calls("/hygiene")).toBe(0); // no extra request just for a link
    const [url] = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.find(([u]) => String(u).includes("/items")) as [string];
    expect(new URL(url, "http://x").searchParams.has("stale")).toBe(false);
  });

  it("redirects an old /memories?stale=1 link to Hygiene with the scope kept", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    window.history.pushState({}, "", "/dashboard/memories?project=synatyx&user=tom&stale=1");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Hygiene", level: 1 })).toBeInTheDocument();
    expect(window.location.pathname + window.location.search).toBe("/dashboard/hygiene?project=synatyx&user=tom");
    expect(calls("/items")).toBe(0);
  });

  it("fills the user switcher with ONE request, however many collections there are", async () => {
    sessionStorage.setItem("synatyx_admin_key", "k");
    render(<App />);
    const sw = await screen.findByTestId("user-switcher");
    expect(calls("/users")).toBe(0); // lazy: nothing until the switcher opens
    await userEvent.click(within(sw).getByRole("button"));
    const opts = await within(sw).findAllByRole("option");
    expect(opts.map((o) => o.textContent)).toEqual([expect.stringMatching(/All users/), expect.stringMatching(/tanertombas/), expect.stringMatching(/tombastaner/)]);
    expect(calls("/users")).toBe(1);
    const [url] = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.find(([u]) => String(u).includes("/users")) as [string];
    expect(new URL(url, "http://x").searchParams.has("collection")).toBe(false); // no per-collection calls
  });

  it("returns to the key screen when the server rejects the key", async () => {
    sessionStorage.setItem("synatyx_admin_key", "wrong");
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 })));
    render(<App />);
    expect(await screen.findByText(/That key was rejected/)).toBeInTheDocument();
    expect(sessionStorage.getItem("synatyx_admin_key")).toBeNull();
  });

  describe("partial results", () => {
    const withFailure = (): void => {
      fixtures["/overview"] = {
        ...overview,
        totals: { ...overview.totals, failed_collections: 1 },
        collections: [...overview.collections, { collection: "ctx_bad", slug: "bad", is_user_global: false, error: true }],
        failed_collections: ["ctx_bad"],
      };
    };
    afterEach(() => {
      fixtures["/overview"] = overview;
      fixtures["/users"] = { count: 2, users: [{ user_id: "tanertombas", total: 9, collections: 2 }, { user_id: "tombastaner", total: 4, collections: 1 }], approximate_collections: [] };
    });

    it("shows one muted warning under the KPIs, and Retry refetches", async () => {
      sessionStorage.setItem("synatyx_admin_key", "k");
      withFailure();
      render(<App />);
      const note = await screen.findByTestId("partial-note");
      expect(note).toHaveTextContent("1 collection could not be read; totals are partial.");
      expect(calls("/overview")).toBe(1);
      await userEvent.click(within(note).getByRole("button", { name: "Retry" }));
      await waitFor(() => expect(calls("/overview")).toBe(2));
    });

    it("does not list the failed collection as a project", async () => {
      sessionStorage.setItem("synatyx_admin_key", "k");
      withFailure();
      render(<App />);
      const sw = await screen.findByTestId("project-switcher");
      await userEvent.click(within(sw).getByRole("button"));
      const opts = (await within(sw).findAllByRole("option")).map((o) => o.textContent);
      expect(opts.some((t) => /bad/.test(t ?? ""))).toBe(false);
      expect(opts.some((t) => /synatyx/.test(t ?? ""))).toBe(true);
    });

    it("shows no warning when every collection was read", async () => {
      sessionStorage.setItem("synatyx_admin_key", "k");
      render(<App />);
      await screen.findByTitle("server version · commit");
      expect(screen.queryByTestId("partial-note")).toBeNull();
    });

    it("shows the same note in the user switcher footer", async () => {
      sessionStorage.setItem("synatyx_admin_key", "k");
      fixtures["/users"] = { count: 1, users: [{ user_id: "tanertombas", total: 9, collections: 1 }], approximate_collections: [], failed_collections: ["ctx_a", "ctx_b"] };
      render(<App />);
      const sw = await screen.findByTestId("user-switcher");
      await userEvent.click(within(sw).getByRole("button"));
      expect(await within(sw).findByTestId("partial-note")).toHaveTextContent("2 collections could not be read; user list is partial.");
    });
  });
});
