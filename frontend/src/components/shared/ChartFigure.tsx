import type { ReactNode } from 'react'
import { Disclosure, Table } from './ui'

/** Recharts paints tick text in the axis stroke colour unless told otherwise; slate-600 ticks meet contrast while the line stays light. */
export const AXIS_STYLE = { stroke: '#94a3b8', tick: { fill: '#475569', fontSize: 12 } }

/** A chart named for screen readers, with its numbers in a table for anyone who can't read the picture. */
export const ChartFigure = ({ label, columns, rows, children }: {
  label: string
  columns: string[]
  rows: ReactNode[][]
  children: ReactNode
}) => (
  <div>
    <div role="img" aria-label={`${label} The data table below lists the values.`}>{children}</div>
    <Disclosure summary="Data table" className="mt-3">
      <Table>
        <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>{row.map((cell, j) => <td key={j} className={j > 0 ? 'tabular-nums' : 'break-words'}>{cell}</td>)}</tr>
          ))}
        </tbody>
      </Table>
    </Disclosure>
  </div>
)
