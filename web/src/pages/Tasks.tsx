import { useMemo } from "react";
import { api } from "../api/client";
import { TASK_STATUSES, type Task, type TaskPatch, type TasksResponse, type TaskStatus } from "../api/types";
import { EmptyState, ErrorState } from "../components/ui";
import { fmt } from "../lib/format";
import { STATUS_LABEL } from "../lib/labels";
import { useScope } from "../lib/scope";
import { useApi } from "../lib/useApi";
import { pageInfo } from "./memories/query";
import { TaskBoard, type BoardData } from "./tasks/TaskBoard";
import { TaskTable } from "./tasks/TaskTable";
import {
  openOf,
  PAGE_SIZE,
  parsePage,
  parsePriority,
  parseStatuses,
  PRIORITIES,
  serializeStatuses,
  tasksKey,
  toggleStatus,
  toTasksQuery,
  totalOf,
  UNASSIGNED,
  withEdits,
} from "./tasks/logic";
import { useTaskEdits } from "./tasks/useTaskEdits";

export default function TasksPage() {
  const { project, user, param, setParams } = useScope();

  const statuses = parseStatuses(param("status"));
  const priority = parsePriority(param("priority"));
  const assignee = param("assignee");
  const view = param("view") === "board" ? "board" : "table";
  const page = parsePage(param("page"));

  // The global project/user switcher scopes the page; the chips and selects narrow it further.
  // Filtering, ordering and paging happen on the server, so a big table never reaches the browser.
  const filters = { statuses, priority, assignee, project, user };
  const tableQ = toTasksQuery(filters, page);
  const table = useApi(view === "table" ? tasksKey(tableQ) : null, (signal) => api.tasks(tableQ, signal));
  // The board asks for each visible status column on its own (first PAGE_SIZE of each).
  const boardKey = `board:${statuses.join(",")}:${tasksKey(toTasksQuery(filters, 0))}`;
  const board = useApi(view === "board" ? boardKey : null, async (signal): Promise<BoardData> => {
    const cols = await Promise.all(statuses.map((s) => api.tasks(toTasksQuery({ ...filters, statuses: [s] }), signal)));
    return Object.fromEntries(statuses.map((s, i) => [s, cols[i] as TasksResponse]));
  });
  const active = view === "board" ? board : table;
  const first: TasksResponse | undefined = view === "board" ? board.data?.[statuses[0] as TaskStatus] : table.data;

  const serverTasks = useMemo<Task[] | undefined>(
    () => (view === "board" ? (board.data ? Object.values(board.data).flatMap((r) => r.tasks) : undefined) : table.data?.tasks),
    [view, board.data, table.data],
  );
  const { edits, edit } = useTaskEdits(serverTasks);
  // After a PATCH the current page reloads, so a row that no longer matches the filter drops out.
  const onEdit = async (task: Task, change: Omit<TaskPatch, "user">): Promise<void> => {
    await edit(task, change);
    active.reload();
  };
  const tableRows = useMemo(() => withEdits(table.data?.tasks ?? [], edits), [table.data, edits]);
  const boardRows = useMemo(
    () => withEdits(board.data ? Object.values(board.data).flatMap((r) => r.tasks) : [], edits),
    [board.data, edits],
  );

  const byStatus = first?.counts.by_status ?? {};
  const inScope = totalOf(byStatus);
  const assignees = first?.assignees ?? [];
  const shownCount = view === "board" ? boardRows.length : tableRows.length;
  const total = table.data?.total ?? 0;
  const { pages, from, to } = pageInfo(total, page, PAGE_SIZE);

  const onToggle = (s: TaskStatus): void => setParams({ status: serializeStatuses(toggleStatus(statuses, s)), page: null });

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Tasks</h1>
          <p>{first ? `${fmt(openOf(byStatus))} open of ${fmt(inScope)}` : "Tasks across projects and users"}</p>
        </div>
      </div>

      <div className="toolbar">
        <div className="seg" role="group" aria-label="View">
          <button className={view === "table" ? "on" : ""} aria-pressed={view === "table"} onClick={() => setParams({ view: null })}>
            Table
          </button>
          <button className={view === "board" ? "on" : ""} aria-pressed={view === "board"} onClick={() => setParams({ view: "board" })}>
            Board
          </button>
        </div>
        <span className="chipset" role="group" aria-label="Status filter">
          {TASK_STATUSES.map((s) => (
            <button key={s} className={`chip-toggle ${statuses.includes(s) ? "on" : ""}`} aria-pressed={statuses.includes(s)} onClick={() => onToggle(s)}>
              <span className="dotc" style={{ background: `var(--s-${s})` }} />
              {STATUS_LABEL[s]}
              {first && <span className="muted mono small"> {fmt(byStatus[s] ?? 0)}</span>}
            </button>
          ))}
        </span>
        <select className="select" aria-label="Priority filter" value={priority} onChange={(e) => setParams({ priority: e.target.value, page: null })}>
          <option value="">Any priority</option>
          {PRIORITIES.map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </select>
        <select className="select" aria-label="Assignee filter" value={assignee} onChange={(e) => setParams({ assignee: e.target.value, page: null })}>
          <option value="">Any assignee</option>
          <option value={UNASSIGNED}>Unassigned</option>
          {assignees.map((a) => (
            <option key={a} value={a}>
              {a}
            </option>
          ))}
        </select>
      </div>

      {active.error ? (
        <ErrorState error={active.error} onRetry={active.reload} what="tasks" />
      ) : active.loading && !active.data ? (
        <TaskTable tasks={[]} assignees={[]} onEdit={onEdit} loading />
      ) : shownCount === 0 && (view === "table" || boardRows.length === 0) ? (
        <EmptyState icon="tasks" title={inScope === 0 && !priority && !assignee ? "No tasks yet" : "No tasks match these filters"}>
          {inScope === 0 && !priority && !assignee ? "Agents add tasks with context_task_add; they appear here." : "Widen the status chips or clear the priority, assignee, project or user filter."}
        </EmptyState>
      ) : view === "board" ? (
        <TaskBoard data={board.data ?? {}} rows={boardRows} statuses={statuses} onEdit={onEdit} />
      ) : (
        <>
          <TaskTable tasks={tableRows} assignees={assignees} onEdit={onEdit} />
          <div className="pager">
            <span>Showing {fmt(from)}–{fmt(to)} of {fmt(total)}</span>
            <div className="grow" />
            <button className="btn sm" disabled={page === 0} onClick={() => setParams({ page: page === 1 ? null : String(page) })}>‹ Prev</button>
            <span className="mono">{Math.min(page, pages - 1) + 1} / {pages}</span>
            <button className="btn sm" disabled={page >= pages - 1} onClick={() => setParams({ page: String(page + 2) })}>Next ›</button>
          </div>
        </>
      )}
    </>
  );
}
