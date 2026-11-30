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
  flexRender, getCoreRowModel, getFilteredRowModel, getPaginationRowModel,
  getSortedRowModel, useReactTable, type Table as TanStackTable, type TableOptions,
} from '@tanstack/react-table'
import { Button } from '@/components/ui/button'
import {
  Table, TableBody, TableCell, TableEmpty, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import { useIcons } from '@/lib/icon-context'
import type { SizeVariant } from '@/lib/size-context'

export type { ColumnDef } from '@tanstack/react-table'

type UseDataTableOptions<TData> = Omit<TableOptions<TData>, 'getCoreRowModel'> & {
  pageSize?: number
}

// oxlint-disable-next-line react/only-export-components -- The registry hook is paired with the table.
export function useDataTable<TData>({
  pageSize = 10, initialState, ...options
}: UseDataTableOptions<TData>) {
  'use no memo'
  // oxlint-disable-next-line react/incompatible-library -- The hook and table readers opt out of compiler memoization.
  return useReactTable<TData>({
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    sortDescFirst: false,
    ...options,
    initialState: {
      ...initialState,
      pagination: { pageIndex: 0, pageSize, ...initialState?.pagination },
    },
  })
}

function DataTableHeader<TData>({ table }: { table: TanStackTable<TData> }) {
  'use no memo'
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
            const label = flexRender(column.columnDef.header, header.getContext())
            return (
              <TableHead key={header.id} colSpan={header.colSpan} scope="col"
                aria-sort={sort === 'asc' ? 'ascending' : sort === 'desc' ? 'descending' : undefined}
                className="whitespace-nowrap text-muted-foreground">
                {canSort ? (
                  <Button variant="ghost" size="xs" className="-mx-2" onClick={column.getToggleSortingHandler()}>
                    {label}<Icon data-icon="inline-end" aria-hidden />
                  </Button>
                ) : header.isPlaceholder ? null : label}
              </TableHead>
            )
          })}
        </TableRow>
      ))}
    </TableHeader>
  )
}

export function DataTable<TData>({ table, size, label }: {
  table: TanStackTable<TData>
  size?: SizeVariant
  label: string
}) {
  'use no memo'
  const rows = table.getRowModel().rows
  return (
    <div className="min-w-0 overflow-x-auto rounded-md border" role="region" aria-label={label} tabIndex={0}>
      <Table aria-label={label} className="min-w-max" size={size}>
        <DataTableHeader table={table} />
        <TableBody>
          {rows.map((row) => (
            <TableRow key={row.id}>
              {row.getVisibleCells().map((cell) => (
                <TableCell key={cell.id} className="whitespace-nowrap tabular-nums">
                  {flexRender(cell.column.columnDef.cell, cell.getContext())}
                </TableCell>
              ))}
            </TableRow>
          ))}
          {!rows.length && <TableEmpty columns={table.getVisibleLeafColumns().length} title="No results" />}
        </TableBody>
      </Table>
    </div>
  )
}

export function DataTablePagination<TData>({ table }: { table: TanStackTable<TData> }) {
  'use no memo'
  const icons = useIcons()
  const Previous = icons['arrow-left']
  const Next = icons['arrow-right']
  const total = table.getFilteredRowModel().rows.length
  const shown = table.getRowModel().rows.length
  const pageCount = Math.max(1, table.getPageCount())
  const page = Math.min(table.getState().pagination.pageIndex + 1, pageCount)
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
