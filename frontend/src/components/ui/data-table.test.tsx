import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { DataTable, DataTablePagination, useDataTable, type ColumnDef } from './data-table'

type Row = { name: string; requests: number }

const columns: ColumnDef<Row>[] = [
  { accessorKey: 'name', header: 'Case', filterFn: 'includesString' },
  { accessorKey: 'requests', header: 'Requests' },
]

const data = Array.from({ length: 12 }, (_, index) => {
  const requests = 12 - index
  return { name: 'Case ' + requests, requests }
})

describe('data table', () => {
  it('sorts natural case names, paginates results, and restarts on a case-insensitive filter', async () => {
    const tables: ReturnType<typeof useDataTable<Row>>[] = []
    function Evidence() {
      const table = useDataTable({ columns, data, getRowId: (row) => row.name })
      tables.push(table)
      return (
        <>
          <DataTable table={table} label="Evidence" />
          <DataTablePagination table={table} />
        </>
      )
    }

    const html = renderToStaticMarkup(<Evidence />)
    const table = tables[0]
    const rows = () => table.getRowModel().rows.map((row) => row.original.requests)
    expect(html).toContain('10 of 12 rows')
    expect(html).toContain('Page 1 of 2')
    expect(rows()).toEqual([12, 11, 10, 9, 8, 7, 6, 5, 4, 3])

    table.getColumn('name')?.toggleSorting()
    expect(rows()).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    // Let TanStack flush its scheduled row-model update before advancing.
    await new Promise<void>((resolve) => queueMicrotask(resolve))
    table.nextPage()
    expect(rows()).toEqual([11, 12])
    expect(table.getCanPreviousPage()).toBe(true)
    expect(table.getCanNextPage()).toBe(false)

    table.getColumn('name')?.setFilterValue('CASE 1')
    await expect.poll(rows).toEqual([1, 10, 11, 12])
    expect(table.getPageCount()).toBe(1)
    expect(table.getCanPreviousPage()).toBe(false)
    expect(table.getCanNextPage()).toBe(false)
  })

  it('renders the empty state with a safe pagination display', () => {
    function EmptyEvidence() {
      const table = useDataTable({ columns, data: [] })
      return (
        <>
          <DataTable table={table} label="Evidence" />
          <DataTablePagination table={table} />
        </>
      )
    }

    const html = renderToStaticMarkup(<EmptyEvidence />)
    expect(html).toContain('No results')
    expect(html).toContain('0 of 0 rows')
    expect(html).toContain('Page 1 of 1')
  })
})
