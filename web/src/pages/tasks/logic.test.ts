import type { Task } from "../../api/types";
import {
  DEFAULT_STATUSES,
  groupByStatus,
  openOf,
  PAGE_SIZE,
  parsePage,
  parsePriority,
  parseStatuses,
  patchFor,
  serializeStatuses,
  tasksKey,
  toggleStatus,
  toTasksQuery,
  totalOf,
  UNASSIGNED,
  withEdits,
  type TaskFilters,
} from "./logic";

const task = (over: Partial<Task>): Task => ({
  id: "t1",
  title: "A task",
  description: "",
  status: "pending",
  priority: "medium",
  project: "synatyx",
  user_id: "tom",
  assignee: null,
  created_at: null,
  ...over,
});

const NO_FILTER: TaskFilters = { statuses: ["pending", "in_progress", "done", "cancelled"], priority: "", assignee: "", project: "", user: "" };

describe("status filter", () => {
  it("defaults to everything but cancelled", () => {
    expect(parseStatuses("")).toEqual(DEFAULT_STATUSES);
    expect(parseStatuses("nonsense")).toEqual(DEFAULT_STATUSES);
  });
  it("parses a list in canonical order and drops unknown values", () => {
    expect(parseStatuses("done,cancelled,bogus")).toEqual(["done", "cancelled"]);
  });
  it("round-trips, writing nothing for the default", () => {
    expect(serializeStatuses(DEFAULT_STATUSES)).toBeNull();
    expect(serializeStatuses(["done", "cancelled"])).toBe("done,cancelled");
  });
  it("toggles a chip but never empties the set", () => {
    expect(toggleStatus(["pending", "done"], "cancelled")).toEqual(["pending", "done", "cancelled"]);
    expect(toggleStatus(["pending", "done"], "done")).toEqual(["pending"]);
    expect(toggleStatus(["pending"], "pending")).toEqual(["pending"]);
  });
});

describe("toTasksQuery", () => {
  it("sends the scope and filters to the server, leaving empty ones out", () => {
    expect(toTasksQuery(NO_FILTER)).toEqual({
      status: NO_FILTER.statuses, priority: undefined, assignee: undefined, project: undefined, user: undefined, offset: 0, limit: PAGE_SIZE,
    });
    const q = toTasksQuery({ statuses: ["done"], priority: "high", assignee: UNASSIGNED, project: "kai", user: "kai-bot" }, 2);
    expect(q).toMatchObject({ status: ["done"], priority: "high", assignee: "__unassigned__", project: "kai", user: "kai-bot", offset: 2 * PAGE_SIZE });
  });
  it("keys every input, so a changed filter or page refetches", () => {
    const a = tasksKey(toTasksQuery(NO_FILTER, 0));
    expect(tasksKey(toTasksQuery(NO_FILTER, 1))).not.toBe(a);
    expect(tasksKey(toTasksQuery({ ...NO_FILTER, assignee: UNASSIGNED }, 0))).not.toBe(a);
    expect(tasksKey(toTasksQuery({ ...NO_FILTER, statuses: ["done"] }, 0))).not.toBe(a);
  });
  it("reads the page from the URL (1-based) and never goes below the first", () => {
    expect(parsePage("")).toBe(0);
    expect(parsePage("1")).toBe(0);
    expect(parsePage("3")).toBe(2);
    expect(parsePage("-4")).toBe(0);
    expect(parsePage("x")).toBe(0);
  });
});

describe("counts", () => {
  it("open is pending plus in progress; total is every status", () => {
    const c = { pending: 400, in_progress: 7, done: 450, cancelled: 10 };
    expect(openOf(c)).toBe(407);
    expect(totalOf(c)).toBe(867);
    expect(openOf({})).toBe(0);
  });
  it("validates priority", () => {
    expect(parsePriority("high")).toBe("high");
    expect(parsePriority("urgent")).toBe("");
  });
});

describe("edits", () => {
  it("takes the user from the row, not from any filter", () => {
    expect(patchFor(task({ user_id: "kai-bot" }), { status: "done" })).toEqual({ user: "kai-bot", status: "done" });
  });
  it("overlays optimistic edits without touching other rows", () => {
    const rows = [task({ id: "a" }), task({ id: "b" })];
    const shown = withEdits(rows, { a: { status: "done" } });
    expect(shown[0]?.status).toBe("done");
    expect(shown[1]).toBe(rows[1]);
    expect(rows[0]?.status).toBe("pending");
  });
  it("groups by status", () => {
    const g = groupByStatus([task({ id: "a" }), task({ id: "b", status: "done" })]);
    expect(g.pending).toHaveLength(1);
    expect(g.done).toHaveLength(1);
    expect(g.cancelled).toHaveLength(0);
  });
});
