/*
Read-only adaptation of the Fluid Functionalism Base UI DataTable.
Upstream: https://www.fluidfunctionalism.com/r/base/data-table.json

MIT License

Copyright (c) 2026 Micka Touillaud

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/

import {
  columnFilteringFeature, createFilteredRowModel, createPaginatedRowModel, createSortedRowModel,
  filterFn_includesString, rowPaginationFeature, rowSortingFeature, sortFn_alphanumeric, sortFn_text,
  tableFeatures, useTable, type ColumnDef as TanStackColumnDef, type ReactTable, type RowData, type TableOptions,
} from '@tanstack/react-table'
import { Button } from '@/components/ui/button'
import {
  Table, TableBody, TableCell, TableEmpty, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import { useIcons } from '@/lib/icon-context'
import type { SizeVariant } from '@/lib/size-context'

const features = tableFeatures({
  columnFilteringFeature,
  rowPaginationFeature,
  rowSortingFeature,
  filteredRowModel: createFilteredRowModel(),
  paginatedRowModel: createPaginatedRowModel(),
  sortedRowModel: createSortedRowModel(),
  filterFns: { includesString: filterFn_includesString },
  sortFns: { alphanumeric: sortFn_alphanumeric, text: sortFn_text },
})

type DataTableInstance<TData extends RowData> = ReactTable<typeof features, TData>
export type ColumnDef<TData extends RowData> = TanStackColumnDef<typeof features, TData>

// oxlint-disable-next-line react/only-export-components -- The registry hook is paired with the table.
export function useDataTable<TData extends RowData>(options: Omit<TableOptions<typeof features, TData>, 'features'>) {
  return useTable({ features, sortDescFirst: false, ...options })
}

function DataTableHeader<TData extends RowData>({ table }: { table: DataTableInstance<TData> }) {
  const icons = useIcons()
  return (
    <TableHeader>
      {table.getHeaderGroups().map((group) => (
        <TableRow key={group.id}>
          {group.headers.map((header) => {
            const column = header.column
            const canSort = column.getCanSort() && !header.isPlaceholder
            const sort = column.getIsSorted()
            const Icon = sort === 'asc' ? icons['arrow-up'] : sort === 'desc' ? icons['arrow-down'] : icons['chevrons-up-down']
            const label = header.isPlaceholder ? null : <table.FlexRender header={header} />
            return (
              <TableHead key={header.id} colSpan={header.colSpan} scope="col"
                aria-sort={sort === 'asc' ? 'ascending' : sort === 'desc' ? 'descending' : undefined}
                className="whitespace-nowrap text-muted-foreground">
                {canSort ? (
                  <Button variant="ghost" size="xs" className="-mx-2" onClick={column.getToggleSortingHandler()}>
                    {label}<Icon data-icon="inline-end" aria-hidden />
                  </Button>
                ) : label}
              </TableHead>
            )
          })}
        </TableRow>
      ))}
    </TableHeader>
  )
}

export function DataTable<TData extends RowData>({ table, size, label }: {
  table: DataTableInstance<TData>
  size?: SizeVariant
  label: string
}) {
  const rows = table.getRowModel().rows
  return (
    <div className="min-w-0 overflow-x-auto rounded-md border" role="region" aria-label={label} tabIndex={0}>
      <Table aria-label={label} className="min-w-max" size={size}>
        <DataTableHeader table={table} />
        <TableBody>
          {rows.map((row) => (
            <TableRow key={row.id}>
              {row.getAllCells().map((cell) => (
                <TableCell key={cell.id} className="whitespace-nowrap tabular-nums">
                  <table.FlexRender cell={cell} />
                </TableCell>
              ))}
            </TableRow>
          ))}
          {!rows.length && <TableEmpty columns={table.getAllLeafColumns().length} title="No results" />}
        </TableBody>
      </Table>
    </div>
  )
}

export function DataTablePagination<TData extends RowData>({ table }: { table: DataTableInstance<TData> }) {
  const icons = useIcons()
  const Previous = icons['arrow-left']
  const Next = icons['arrow-right']
  const total = table.getFilteredRowModel().rows.length
  const shown = table.getRowModel().rows.length
  const pageCount = Math.max(1, table.getPageCount())
  const page = Math.min(table.state.pagination.pageIndex + 1, pageCount)
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-xs tabular-nums text-muted-foreground">
      <span aria-live="polite">{shown} of {total} rows</span>
      <div className="flex items-center gap-1 whitespace-nowrap">
        <span>Page {page} of {pageCount}</span>
        <Button variant="ghost" size="icon-sm" aria-label="Previous page"
          disabled={!table.getCanPreviousPage()} onClick={() => table.previousPage()}>
          <Previous aria-hidden />
        </Button>
        <Button variant="ghost" size="icon-sm" aria-label="Next page"
          disabled={!table.getCanNextPage()} onClick={() => table.nextPage()}>
          <Next aria-hidden />
        </Button>
      </div>
    </div>
  )
}
