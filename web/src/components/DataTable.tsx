import { Fragment, type ReactNode } from "react";

export interface Column<T> {
  id: string;
  header: string;
  cell: (row: T) => ReactNode;
  className?: string;
}

interface DataTableProps<T> {
  /** Accessible name for the table, rendered as a screen-reader caption. */
  label: string;
  columns: Column<T>[];
  rows: T[];
  rowId: (row: T) => string;
  /** Optional expanded content, rendered as a full-width row beneath its item. */
  details?: (row: T) => ReactNode | null;
  detailsId?: (row: T) => string;
}

/**
 * A typed table: columns decide the header and every cell, the caller owns the
 * rows. The caption names the table for assistive technology and each header
 * cell is a `th[scope=col]`; the container scrolls horizontally instead of
 * squeezing the columns on a narrow screen.
 */
export function DataTable<T>({
  label,
  columns,
  rows,
  rowId,
  details,
  detailsId,
}: DataTableProps<T>) {
  return (
    <div className="relative overflow-x-auto rounded-panel border border-line-subtle">
      <table className="w-full border-collapse text-left text-[13px]">
        <caption className="sr-only">{label}</caption>
        <thead>
          <tr className="bg-surface text-[11px] text-muted">
            {columns.map((column) => (
              <th
                key={column.id}
                scope="col"
                className={`px-3 py-2 font-medium ${column.className ?? ""}`}
              >
                {column.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const key = rowId(row);
            const detail = details?.(row) ?? null;
            return (
              <Fragment key={key}>
                <tr className="border-t border-line-subtle align-top">
                  {columns.map((column) => (
                    <td
                      key={column.id}
                      className={`px-3 py-2 ${column.className ?? ""}`}
                    >
                      {column.cell(row)}
                    </td>
                  ))}
                </tr>
                {detail
                  ? (
                    <tr
                      id={detailsId?.(row)}
                      className="border-t border-line-subtle bg-surface/40"
                    >
                      <td
                        colSpan={columns.length}
                        className="px-3 py-2 text-[12px] text-muted"
                      >
                        {detail}
                      </td>
                    </tr>
                  )
                  : null}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
