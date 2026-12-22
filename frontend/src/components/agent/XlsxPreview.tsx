import {
  createSortedRowModel,
  rowSortingFeature,
  sortFn_alphanumeric,
  sortFn_text,
  tableFeatures,
  useTable,
  type ColumnDef,
} from '@tanstack/react-table'
import { useVirtualizer } from '@tanstack/react-virtual'
import { ArrowDown, ArrowUp, ChevronsUpDown } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { CellValue, Sheet } from 'read-excel-file/universal-single-thread'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { errorMessage } from '@/lib/api'

const features = tableFeatures({
  rowSortingFeature,
  sortedRowModel: createSortedRowModel(),
  sortFns: { alphanumeric: sortFn_alphanumeric, text: sortFn_text },
})

interface SpreadsheetRow {
  rowNumber: number
  cells: (CellValue | null)[]
  formatted: string[]
  searchText: string
}

function excelColumnLabel(index: number): string {
  let remaining = index + 1
  let label = ''
  while (remaining > 0) {
    const digit = (remaining - 1) % 26
    label = String.fromCharCode(65 + digit) + label
    remaining = Math.floor((remaining - 1) / 26)
  }
  return label
}

function formatCellValue(value: CellValue | null | undefined): string {
  if (value === null || value === undefined) return ''
  if (value instanceof Date) {
    if (Number.isNaN(value.getTime())) return ''
    const iso = value.toISOString()
    return iso.endsWith('T00:00:00.000Z') ? iso.slice(0, 10) : iso
  }
  if (typeof value === 'boolean') return value ? 'TRUE' : 'FALSE'
  return String(value)
}

function buildSheetModel(sheet: Sheet) {
  let columnCount = 0
  for (const row of sheet.data) {
    if (row.length > columnCount) columnCount = row.length
  }
  const rows: SpreadsheetRow[] = sheet.data.map((rawRow, index) => {
    const cells = Array.from({ length: columnCount }, (_, columnIndex) => rawRow[columnIndex] ?? null)
    const formatted = cells.map(formatCellValue)
    return {
      rowNumber: index + 1,
      cells,
      formatted,
      searchText: formatted.join('\t').toLowerCase(),
    }
  })
  return { columnCount, rows }
}

function buildColumns(columnCount: number): ColumnDef<typeof features, SpreadsheetRow>[] {
  const rowNumberColumn: ColumnDef<typeof features, SpreadsheetRow> = {
    id: 'row_number',
    header: '#',
    accessorFn: (row) => row.rowNumber,
    enableSorting: false,
    cell: ({ row }) => row.original.rowNumber,
  }
  const dataColumns = Array.from(
    { length: columnCount },
    (_, columnIndex): ColumnDef<typeof features, SpreadsheetRow> => ({
      id: `col_${columnIndex}`,
      header: excelColumnLabel(columnIndex),
      accessorFn: (row) => row.formatted[columnIndex] ?? '',
      sortFn: 'alphanumeric',
      cell: ({ row }) => row.original.formatted[columnIndex] ?? '',
    }),
  )
  return [rowNumberColumn, ...dataColumns]
}

export function XlsxPreview({ bytes }: { bytes: Uint8Array }) {
  const [sheets, setSheets] = useState<Sheet[]>()
  const [activeIndex, setActiveIndex] = useState(0)
  const [error, setError] = useState('')

  useEffect(() => {
    let closed = false

    async function load() {
      setSheets(undefined)
      setActiveIndex(0)
      setError('')
      const { default: readXlsxFile } = await import('read-excel-file/universal-single-thread')
      if (closed) return
      const loaded = await readXlsxFile(bytes.slice())
      if (!closed) setSheets(loaded)
    }

    void load().catch((failure) => {
      if (!closed) setError(errorMessage(failure))
    })
    return () => {
      closed = true
    }
  }, [bytes])

  if (error) return <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>
  if (!sheets) return <p role="status" className="p-4 text-muted-foreground">Loading workbook…</p>
  if (!sheets.length) return <p className="p-4 text-muted-foreground">This workbook has no sheets.</p>

  const safeIndex = Math.min(activeIndex, sheets.length - 1)
  const activeSheet = sheets[safeIndex]

  return (
    <div className="flex min-w-0 flex-col">
      {sheets.length > 1 && (
        <div className="overflow-x-auto border-b px-3 py-2">
          <Tabs value={String(safeIndex)} onValueChange={(value) => setActiveIndex(Number(value))}>
            <TabsList aria-label="Workbook sheets">
              {sheets.map((sheet, index) => (
                <TabsTrigger key={`${sheet.sheet}-${index}`} value={String(index)}>
                  {sheet.sheet || `Sheet ${index + 1}`}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        </div>
      )}
      <SheetTable key={safeIndex} sheet={activeSheet} />
    </div>
  )
}

function SheetTable({ sheet }: { sheet: Sheet }) {
  const [query, setQuery] = useState('')
  const scrollRef = useRef<HTMLDivElement>(null)
  const { columnCount, rows } = useMemo(() => buildSheetModel(sheet), [sheet])
  const filteredRows = useMemo(() => {
    const term = query.trim().toLowerCase()
    if (!term) return rows
    return rows.filter((row) => row.searchText.includes(term))
  }, [query, rows])
  const columns = useMemo(() => buildColumns(columnCount), [columnCount])

  const table = useTable({
    features,
    data: filteredRows,
    columns,
    getRowId: (row) => String(row.rowNumber),
    sortDescFirst: false,
  })
  const tableRows = table.getRowModel().rows

  // oxlint-disable-next-line react/incompatible-library -- TanStack Virtual returns non-memoizable helpers consumed only inside SheetTable.
  const rowVirtualizer = useVirtualizer({
    count: tableRows.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 36,
    overscan: 12,
    initialRect: { width: 800, height: 600 },
  })
  const virtualRows = rowVirtualizer.getVirtualItems()
  const topPadding = virtualRows.length > 0 ? virtualRows[0].start : 0
  const bottomPadding =
    virtualRows.length > 0
      ? rowVirtualizer.getTotalSize() - virtualRows[virtualRows.length - 1].end
      : 0

  if (columnCount === 0 || rows.length === 0) {
    return (
      <div className="p-4">
        <p className="text-sm text-muted-foreground">
          {sheet.sheet ? `${sheet.sheet}: ` : ''}This sheet is empty.
        </p>
      </div>
    )
  }

  const rowCountLabel = query.trim()
    ? `${filteredRows.length} of ${rows.length} rows`
    : `${rows.length} ${rows.length === 1 ? 'row' : 'rows'}`
  const columnCountLabel = `${columnCount} ${columnCount === 1 ? 'column' : 'columns'}`

  return (
    <div className="flex min-w-0 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2">
        <div className="flex min-w-0 items-center gap-3">
          <span className="truncate text-sm font-medium">{sheet.sheet || 'Sheet 1'}</span>
          <span className="text-xs text-muted-foreground tabular-nums" aria-live="polite">
            {rowCountLabel} · {columnCountLabel}
          </span>
        </div>
        <Input
          type="search"
          aria-label="Filter rows"
          placeholder="Filter rows…"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          className="max-w-56"
        />
      </div>
      <div
        ref={scrollRef}
        role="region"
        aria-label={`${sheet.sheet || 'Sheet 1'} spreadsheet preview`}
        tabIndex={0}
        className="max-h-[62dvh] min-w-0 overflow-auto overscroll-contain"
      >
        <Table className="min-w-max" size="compact">
          <TableHeader className="sticky top-0 z-20 bg-surface-3">
            {table.getHeaderGroups().map((group) => (
              <TableRow key={group.id} keepRule>
                {group.headers.map((header) => {
                  const column = header.column
                  const canSort = column.getCanSort() && !header.isPlaceholder
                  const sort = column.getIsSorted()
                  const SortIcon =
                    sort === 'asc' ? ArrowUp : sort === 'desc' ? ArrowDown : ChevronsUpDown
                  const label = header.isPlaceholder ? null : <table.FlexRender header={header} />
                  return (
                    <TableHead
                      key={header.id}
                      scope="col"
                      aria-sort={sort === 'asc' ? 'ascending' : sort === 'desc' ? 'descending' : undefined}
                      className="whitespace-nowrap border-r bg-surface-3 text-muted-foreground last:border-r-0"
                    >
                      {canSort ? (
                        <Button
                          variant="ghost"
                          size="xs"
                          className="-mx-2"
                          onClick={column.getToggleSortingHandler()}
                        >
                          {label}
                          <SortIcon data-icon="inline-end" aria-hidden />
                        </Button>
                      ) : (
                        label
                      )}
                    </TableHead>
                  )
                })}
              </TableRow>
            ))}
          </TableHeader>
          <TableBody>
            {topPadding > 0 && (
              <tr aria-hidden="true">
                <td colSpan={columnCount + 1} className="p-0" style={{ height: topPadding }} />
              </tr>
            )}
            {virtualRows.map((virtualRow) => {
              const row = tableRows[virtualRow.index]
              if (!row) return null
              return (
                <TableRow
                  key={row.id}
                  index={virtualRow.index}
                  ref={rowVirtualizer.measureElement}
                  data-index={virtualRow.index}
                >
                  {row.getAllCells().map((cell, cellIndex) => {
                    const raw = cellIndex === 0 ? null : row.original.cells[cellIndex - 1]
                    const isNumeric = cellIndex === 0 || typeof raw === 'number'
                    return (
                      <TableCell
                        key={cell.id}
                        className={
                          isNumeric
                            ? 'whitespace-nowrap border-r text-right tabular-nums last:border-r-0'
                            : 'whitespace-nowrap border-r last:border-r-0'
                        }
                      >
                        <table.FlexRender cell={cell} />
                      </TableCell>
                    )
                  })}
                </TableRow>
              )
            })}
            {bottomPadding > 0 && (
              <tr aria-hidden="true">
                <td colSpan={columnCount + 1} className="p-0" style={{ height: bottomPadding }} />
              </tr>
            )}
            {tableRows.length === 0 && (
              <tr>
                <td colSpan={columnCount + 1} className="p-4 text-center text-sm text-muted-foreground">
                  No matching rows.
                </td>
              </tr>
            )}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}
