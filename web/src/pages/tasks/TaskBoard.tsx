import { TASK_STATUSES, type Task, type TasksResponse, type TaskStatus } from "../../api/types";
import { Agent, ProjTag } from "../../components/ui";
import { fmt } from "../../lib/format";
import { STATUS_LABEL } from "../../lib/labels";
import { PrioritySelect, StatusSelect, type OnEdit } from "./controls";
import { groupByStatus } from "./logic";

/** One server response per visible status column (each its own first page). */
export type BoardData = Partial<Record<TaskStatus, TasksResponse>>;

/** `rows` are the fetched rows with pending edits applied; the column headers show the server's totals. */
export function TaskBoard({ data, rows, statuses, onEdit }: { data: BoardData; rows: readonly Task[]; statuses: readonly TaskStatus[]; onEdit: OnEdit }) {
  const groups = groupByStatus(rows);
  const shown = TASK_STATUSES.filter((s) => statuses.includes(s));
  return (
    <div className="board" style={{ gridTemplateColumns: `repeat(${Math.max(shown.length, 1)}, minmax(200px, 1fr))` }}>
      {shown.map((s) => {
        const total = data[s]?.total ?? groups[s].length;
        const more = Math.max(0, total - (data[s]?.tasks.length ?? groups[s].length));
        return (
          <section key={s} className="col" aria-label={STATUS_LABEL[s]}>
            <div className="col-h">
              <span className="dotc" style={{ background: `var(--s-${s})` }} />
              {STATUS_LABEL[s]}
              <span className="n">{fmt(total)}</span>
            </div>
            {groups[s].map((t) => (
              <div key={t.id} className="bcard" data-testid="task-card" style={{ ["--sc" as string]: `var(--s-${s})` }}>
                <div className="t">{t.title}</div>
                <div className="m">
                  <ProjTag project={t.project} />
                  <Agent name={t.assignee} />
                </div>
                <div className="m">
                  <StatusSelect task={t} onEdit={onEdit} />
                  <PrioritySelect task={t} onEdit={onEdit} />
                </div>
              </div>
            ))}
            {more > 0 && <p className="muted small" data-testid="board-more">+{fmt(more)} more</p>}
          </section>
        );
      })}
    </div>
  );
}
