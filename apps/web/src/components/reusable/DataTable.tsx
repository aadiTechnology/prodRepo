/**
 * DataTable — Reusable (Phase 7)
 * Generic table with configurable columns, loading and empty states. Theme-driven.
 */

import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  CircularProgress,
  Box,
  alpha
} from "@mui/material";
import { type Key, ReactNode } from "react";
import { colorTokens } from "../../tokens/colors";

export interface DataTableColumn<T> {
  id: string;
  label: ReactNode;
  align?: "left" | "right" | "center";
  /** Custom cell render. If not set, renders row[id] or row[field]. */
  render?: (row: T, index: number) => ReactNode;
  /** Field key when render is not provided. Defaults to id. */
  field?: keyof T | string;
  /** Custom header render. If provided, overrides label in header. */
  renderHeader?: () => ReactNode;
  /** Optional width for column. */
  width?: string | number;
  /** Optional alignment for header. */
  headerAlign?: "left" | "right" | "center";
}

export interface DataTableProps<T> {
  columns: DataTableColumn<T>[];
  data: T[];
  loading?: boolean;
  emptyMessage?: ReactNode;
  /** Optional row actions (e.g. Edit/Delete). */
  renderRowActions?: (row: T) => ReactNode;
  stickyHeader?: boolean;
  size?: "small" | "medium";
  /** Max height for TableContainer (e.g. "calc(100vh - 200px)"). Optional. */
  maxHeight?: string | number;
  /** Optional row click handler. */
  onRowClick?: (row: T) => void;
  /** Stable row key when index is not sufficient. */
  getRowKey?: (row: T, index: number) => Key;
  /** Optional function to return custom styles for a row. */
  getRowSx?: (row: T) => any;
  /** Stable test hook for the table wrapper. */
  "data-testid"?: string;
  /** Returns a stable row test hook (e.g. grid-invoices-row-42). */
  rowTestId?: (row: T, index: number) => string | undefined;
  /** Test hook for the empty state row. */
  emptyTestId?: string;
  /** Test hook for the loading state container. */
  loadingTestId?: string;
  /** Use fixed table layout so explicit column widths stay consistent. */
  fixedLayout?: boolean;
  /** Optional width for the actions column when using fixed layout. */
  actionsColumnWidth?: string | number;
}

function getCellValue<T>(row: T, field: keyof T | string): ReactNode {
  const v = (row as Record<string, unknown>)[field as string];
  if (Array.isArray(v)) return v.join(", ");
  return v != null ? String(v) : "";
}

export default function DataTable<T extends object>({
  columns,
  data,
  loading = false,
  emptyMessage = "No data",
  renderRowActions,
  stickyHeader = true,
  size = "small",
  maxHeight,
  onRowClick,
  getRowKey,
  getRowSx,
  "data-testid": dataTestId,
  rowTestId,
  emptyTestId,
  loadingTestId,
  fixedLayout = false,
  actionsColumnWidth,
}: DataTableProps<T>) {
  const hasActions = renderRowActions != null;
  // Defensive: always use an array
  const safeData = Array.isArray(data) ? data : [];
  return (
    <TableContainer
      data-testid={dataTestId}
      sx={{
        flex: 1,
        minHeight: 0,
        // Allow shrinking on flex axes so overflowX can scroll (default min-width: auto prevents this).
        minWidth: 0,
        maxHeight: maxHeight ?? undefined,
        overflowX: "auto",
        overflowY: "auto",
        WebkitOverflowScrolling: "touch",
      }}
    >
      {loading ? (
        <Box data-testid={loadingTestId} sx={{ display: "flex", justifyContent: "center", p: 4 }}>
          <CircularProgress sx={(t) => ({ color: t.palette.primary.main })} />
        </Box>
      ) : (
        <Table
          size={size}
          stickyHeader={stickyHeader}
          sx={{
            borderCollapse: "separate",
            borderSpacing: 0,
            minWidth: fixedLayout ? "100%" : { xs: "max-content", sm: "auto" },
            ...(fixedLayout ? { tableLayout: "fixed", width: "100%" } : {}),
          }}
        >
          <TableHead>
            <TableRow>
              {columns.map((col) => (
                <TableCell
                  key={col.id}
                  align={col.headerAlign ?? col.align}
                  sx={(theme) => ({
                    width: col.width,
                    fontWeight: 800,
                    color: "#ffffff",
                    fontSize: "0.85rem",
                    px: 2,
                    py: 1.5,
                    background: `linear-gradient(135deg, ${colorTokens.preschool.turquoise.main} 0%, ${colorTokens.primary.main} 100%)`,
                    borderBottom: `1px solid ${colorTokens.border.default}`,
                    whiteSpace: 'nowrap',
                    textTransform: 'uppercase',
                    letterSpacing: '0.5px'
                  })}
                >
                  {col.renderHeader ? col.renderHeader() : col.label}
                </TableCell>
              ))}
              {hasActions && (
                <TableCell
                  align="center"
                  sx={(theme) => ({
                    width: actionsColumnWidth,
                    fontWeight: 800,
                    color: "#ffffff",
                    fontSize: "0.85rem",
                    px: 2,
                    py: 1.5,
                    background: `linear-gradient(135deg, ${colorTokens.preschool.turquoise.main} 0%, ${colorTokens.primary.main} 100%)`,
                    borderBottom: `1px solid ${colorTokens.border.default}`,
                    textTransform: 'uppercase',
                    letterSpacing: '0.5px',
                    whiteSpace: 'nowrap'
                  })}
                >
                  Actions
                </TableCell>
              )}
            </TableRow>
          </TableHead>
          <TableBody>
            {safeData.length === 0 ? (
              <TableRow data-testid={emptyTestId}>
                <TableCell colSpan={columns.length + (hasActions ? 1 : 0)} align="center" sx={{ py: 8 }}>
                  {emptyMessage}
                </TableCell>
              </TableRow>
            ) : (
              safeData.map((row, idx) => (
                <TableRow
                  key={getRowKey ? getRowKey(row, idx) : idx}
                  data-testid={rowTestId?.(row, idx)}
                  hover
                  sx={(theme) => ({
                    fontWeight: 500,
                    color: colorTokens.text.secondary,
                    "&.MuiTableRow-hover:hover": {
                      bgcolor: alpha(colorTokens.background.default, 0.6),
                    },
                    cursor: onRowClick ? "pointer" : "default",
                    transition: "background-color 0.2s ease",
                    ...(getRowSx ? getRowSx(row) : {}),
                  })}
                  onClick={onRowClick ? () => onRowClick(row) : undefined}
                >
                  {columns.map((col) => (
                    <TableCell
                      key={col.id}
                      align={col.align}
                      sx={(theme) => ({
                        width: col.width,
                        color: "inherit",
                        py: 1.5,
                        px: 2,
                        fontSize: "0.875rem",
                        borderBottom: `1px solid ${colorTokens.border.subtle}`,
                        fontFamily: "inherit",
                        fontStyle: "inherit",
                        fontWeight: "inherit",
                        whiteSpace: { xs: 'nowrap', sm: 'normal' },
                      })}
                    >
                      {col.render ? col.render(row, idx) : getCellValue(row, (col.field as string) ?? col.id)}
                    </TableCell>
                  ))}
                  {hasActions && (
                    <TableCell align="center" sx={{ py: 1.5, px: 2, borderBottom: `1px solid ${colorTokens.border.subtle}`, whiteSpace: { xs: 'nowrap', sm: 'normal' } }}>
                      <Box sx={{ display: "flex", justifyContent: "center", alignItems: "center" }}>
                        {renderRowActions(row)}
                      </Box>
                    </TableCell>
                  )}
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      )}
    </TableContainer>
  );
}
