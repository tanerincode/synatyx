import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "../App";

const overview = { totals: { total: 0, active: 0, deprecated: 0, pinned: 0, by_layer: { L1: 0, L2: 0, L3: 0, L4: 0 }, collections: 0, open_tasks: 0 }, collections: [], server: { version: "1", commit: "x", tools: 1 } };
const index = { collection: "ctx_app__index", project: "app", files: 2, chunks: 3, by_language: { python: 2 }, last_indexed_at: "2026-08-03T10:00:00Z", users: ["u"] };
const graph = {
  collection: "ctx_app__index",
  truncated: false,
  nodes: [
    { id: "root", label: "app", kind: "project", language: null, chunks: 0 },
    { id: "d:src", label: "src", kind: "dir", language: null, chunks: 0 },
    { id: "f:src/a.py", label: "src/a.py", kind: "file", language: "python", chunks: 2, indexed_at: null },
    { id: "f:README.md", label: "README.md", kind: "file", language: "markdown", chunks: 1, indexed_at: null },
  ],
  edges: [
    { source: "d:src", target: "root", type: "in" },
    { source: "f:src/a.py", target: "d:src", type: "in" },
    { source: "f:README.md", target: "root", type: "in" },
  ],
};

function stub(indexes: Record<string, unknown>) {
  const chunkCalls: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const u = new URL(url, "http://x");
    const path = u.pathname.replace("/dashboard/api", "");
    if (path === "/index_chunks") chunkCalls.push(u);
    const body: Record<string, unknown> = {
      "/overview": overview,
      "/briefs": { briefs: [] },
      "/indexes": indexes,
      "/index_graph": graph,
      "/index_chunks": { collection: "ctx_app__index", total: 0, count: 0, chunks: [] },
    };
    return new Response(JSON.stringify(body[path] ?? {}), { status: path in body ? 200 : 404 });
  }));
  return chunkCalls;
}

beforeEach(() => {
  sessionStorage.setItem("synatyx_admin_key", "k");
  window.history.pushState({}, "", "/dashboard/code");
});
afterEach(() => vi.unstubAllGlobals());

describe("Code index page", () => {
  it("a file click asks for that exact path, not a substring search", async () => {
    const calls = stub({ count: 1, indexes: [index], empty_count: 0, failed_collections: [] });
    render(<App />);
    const tree = await screen.findByRole("tree", { name: "Indexed files" });
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    await userEvent.click(within(tree).getByRole("treeitem", { name: /README\.md/ }));
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("path")).toBe("README.md"));
    expect(calls.at(-1)?.searchParams.has("q")).toBe(false);
  });

  it("a directory click keeps filtering by substring, and a search wins over a file", async () => {
    const calls = stub({ count: 1, indexes: [index], empty_count: 0, failed_collections: [] });
    render(<App />);
    const tree = await screen.findByRole("tree", { name: "Indexed files" });
    await userEvent.click(within(tree).getByRole("treeitem", { name: /src/ }));
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("q")).toBe("src"));
    expect(calls.at(-1)?.searchParams.has("path")).toBe(false);
    await userEvent.type(screen.getByRole("textbox", { name: "Search path or symbol" }), "run");
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("q")).toBe("run"), { timeout: 2000 });
    expect(calls.at(-1)?.searchParams.has("path")).toBe(false);
  });

  it("says how many empty indexes were left out", async () => {
    stub({ count: 1, indexes: [index], empty_count: 301, failed_collections: [] });
    render(<App />);
    expect(await screen.findByTestId("empty-indexes")).toHaveTextContent("301 empty indexes hidden");
    expect(screen.queryByTestId("partial-note")).toBeNull();
  });

  it("shows nothing about empties when there are none, and says so for one", async () => {
    stub({ count: 1, indexes: [index], empty_count: 1, failed_collections: [] });
    render(<App />);
    expect(await screen.findByTestId("empty-indexes")).toHaveTextContent("1 empty index hidden");
  });

  it("warns that the list is partial when a collection could not be read, and drops its row", async () => {
    stub({
      count: 1, empty_count: 0, failed_collections: ["ctx_bad__index"],
      indexes: [index, { collection: "ctx_bad__index", project: "bad", error: true }],
    });
    render(<App />);
    expect(await screen.findByTestId("partial-note")).toHaveTextContent("1 collection could not be read");
    expect(screen.queryByTestId("empty-indexes")).toBeNull();
    const table = screen.getByRole("table", { name: "Indexed projects" });
    expect(within(table).queryByText("bad")).toBeNull();
  });
});
