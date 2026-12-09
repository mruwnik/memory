import { describe, it, expect, vi } from 'vitest'
import { renderWithUser, screen, waitFor } from '@/test/utils'
import { AccessSelects, CollectSelect, ProjectField, ScheduleButton, SyncScheduleFields, useBusy } from './shared'

const projects = [{ id: 3, title: 'Alpha', repo_path: 'o/alpha' }]

describe('ProjectField', () => {
  it.each([
    ['on', new Set(['teams']), 1],
    ['off', new Set<string>(), 0],
  ])('while teams is %s', (_state, modules, count) => {
    renderWithUser(<ProjectField hint="h" value={undefined} projects={projects} onChange={() => {}} />, { modules })
    expect(screen.queryAllByLabelText('Project')).toHaveLength(count)
  })

  it.each([
    [3, 'Alpha (o/alpha)'],
    [42, 'Project #42'],
  ])('shows project %i as selected even when it is not among the options', (value, shown) => {
    renderWithUser(<ProjectField hint="h" value={value} projects={projects} onChange={() => {}} />, { modules: new Set(['teams']) })
    expect(screen.getByRole('option', { selected: true })).toHaveTextContent(shown)
  })
})

describe('AccessSelects', () => {
  it.each([
    ['on', new Set(['teams']), 1],
    ['off', new Set<string>(), 0],
  ])('keeps sensitivity and gates the project select while teams is %s', (_state, modules, count) => {
    renderWithUser(
      <AccessSelects projectId={undefined} sensitivity="basic" projects={projects} onChange={() => {}} />,
      { modules },
    )
    expect(screen.getByLabelText('Sensitivity')).toBeInTheDocument()
    expect(screen.queryAllByLabelText('Project')).toHaveLength(count)
  })
})

describe('inline row selects', () => {
  it('saves only the value the user settles on', async () => {
    const onChange = vi.fn()
    const { user } = renderWithUser(<AccessSelects projectId={undefined} sensitivity="basic" projects={projects} onChange={onChange} />)
    const select = screen.getByLabelText('Sensitivity')
    await user.selectOptions(select, 'internal')
    await user.selectOptions(select, 'confidential')
    expect(onChange).not.toHaveBeenCalled()
    expect(select).toHaveValue('confidential')

    await waitFor(() => expect(onChange).toHaveBeenCalled())
    expect(onChange.mock.calls).toEqual([[{ sensitivity: 'confidential' }]])
  })

  it('saves at once when focus leaves', async () => {
    const onChange = vi.fn()
    const { user } = renderWithUser(<CollectSelect value={null} inherited onChange={onChange} />)
    await user.selectOptions(screen.getByLabelText('Collect messages'), 'skip')
    await user.tab()
    expect(onChange.mock.calls).toEqual([[false]])
  })

  // Channel and chat rows save through useBusy, which must pass a failure on.
  const BusyRow = ({ save }: { save: () => Promise<unknown> }) => {
    const [busy, run] = useBusy(save)
    return <CollectSelect value={null} inherited busy={busy} onChange={run} />
  }

  const direct = (save: () => Promise<unknown>) => <CollectSelect value={null} inherited onChange={save} />
  const throughUseBusy = (save: () => Promise<unknown>) => <BusyRow save={save} />

  it.each([
    ['rejects', () => Promise.reject(new Error('refused')), direct],
    ['resolves false', () => Promise.resolve(false), direct],
    ['resolves false through useBusy', () => Promise.resolve(false), throughUseBusy],
  ])('shows the saved value again when the save %s', async (_how, save, row) => {
    const { user } = renderWithUser(row(save))
    const select = screen.getByLabelText('Collect messages')
    await user.selectOptions(select, 'skip')
    await user.tab()
    await waitFor(() => expect(select).toHaveValue('inherit'))
  })

  it('stays usable while a save is in flight', () => {
    renderWithUser(<CollectSelect value={null} inherited busy onChange={vi.fn()} />)
    const select = screen.getByLabelText('Collect messages')
    expect(select).toBeEnabled()
    expect(select).toHaveAttribute('aria-busy', 'true')
  })
})

describe('SyncScheduleFields', () => {
  it.each([
    [{ check_interval: 60 }, ['Sync every']],
    [{ check_interval: 60, ingest_delay: 0 }, ['Sync every', 'Wait before ingesting']],
    [{ check_interval: 60, days_back: 30, max_items: 100 }, ['Sync every', 'Look back (days)', 'Max items per sync']],
  ])('shows only the knobs the source has', (value, labels) => {
    renderWithUser(<SyncScheduleFields value={value} onChange={() => {}} />)
    const shown = ['Sync every', 'Wait before ingesting', 'Look back (days)', 'Max items per sync']
      .filter(label => screen.queryByText(label) || screen.queryByLabelText(label))
    expect(shown).toEqual(labels)
  })

  it('keeps the other fields when one changes', async () => {
    const onChange = vi.fn()
    const { user } = renderWithUser(<SyncScheduleFields value={{ check_interval: 60, ingest_delay: 0, extra: 'x' }} onChange={onChange} />)
    const delayHours = screen.getAllByLabelText('Hours')[1]
    await user.clear(delayHours)
    await user.type(delayHours, '7')
    expect(onChange).toHaveBeenLastCalledWith({ check_interval: 60, ingest_delay: 7 * 60, extra: 'x' })
  })
})

describe('ScheduleButton', () => {
  it('saves the edited schedule and closes', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined)
    const { user } = renderWithUser(<ScheduleButton schedule={{ check_interval: 60 }} onSave={onSave} />)
    await user.click(screen.getByRole('button', { name: 'Schedule' }))
    const hours = screen.getByLabelText('Hours')
    await user.clear(hours)
    await user.type(hours, '3')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenCalledWith({ check_interval: 180 })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})
