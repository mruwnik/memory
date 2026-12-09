import { describe, it, expect, vi } from 'vitest'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState, type FormEvent } from 'react'
import { createMemoryRouter, Link, MemoryRouter, RouterProvider, useSearchParams } from 'react-router-dom'
import { Button, Combobox, ConfirmButton, Page, CopyButton, Field, Fieldset, Input, List, Modal, MultiSelect, NewTabLink, Row, SplitView, Tabs, useActionNotice, useUnsavedGuard } from './ui'

describe('ConfirmButton', () => {
  it('focuses Cancel, keeps Tab inside the dialog, and returns focus to the trigger', async () => {
    const user = userEvent.setup()
    render(<ConfirmButton confirm="Delete it?" onConfirm={vi.fn()} />)
    const trigger = screen.getByRole('button', { name: 'Delete' })
    await user.click(trigger)

    const cancel = screen.getByRole('button', { name: 'Cancel' })
    expect(cancel).toHaveFocus()
    await user.tab()
    await user.tab()
    expect(cancel).toHaveFocus()

    await user.click(cancel)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('cancelling inside a form does not submit the form', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn((e: FormEvent) => e.preventDefault())
    render(<form onSubmit={onSubmit}><ConfirmButton confirm="Clear it?" onConfirm={vi.fn()} /></form>)
    await user.click(screen.getByRole('button', { name: 'Delete' }))

    await user.click(screen.getByRole('button', { name: 'Cancel' }))

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(onSubmit).not.toHaveBeenCalled()
  })
})

describe('ConfirmButton actions', () => {
  const Rows = ({ onDelete }: { onDelete: () => Promise<void> }) => {
    const [rows, setRows] = useState(['a', 'b'])
    return rows.map(row => (
      <ConfirmButton key={row} confirm="Delete it?" aria-label={`Delete ${row}`}
        onConfirm={async () => { await onDelete(); setRows(rs => rs.filter(r => r !== row)) }} />
    ))
  }
  const InPage = ({ children }: { children: React.ReactNode }) => <main id="main" tabIndex={-1}>{children}</main>
  const InModal = ({ children }: { children: React.ReactNode }) => (
    <InPage><Modal title="Team members" onClose={() => {}}>{children}</Modal></InPage>
  )

  it.each([
    ['the page', InPage, () => document.getElementById('main')],
    ['the open modal', InModal, () => screen.getByRole('dialog', { name: 'Team members' })],
  ])('is busy while the action runs, then keeps focus in %s when its row is gone', async (_where, Wrapper, focusTarget) => {
    const user = userEvent.setup()
    let finish: () => void = () => {}
    render(<Wrapper><Rows onDelete={() => new Promise<void>(resolve => { finish = resolve })} /></Wrapper>)
    await user.click(screen.getByRole('button', { name: 'Delete a' }))
    await user.click(within(screen.getByRole('dialog', { name: /Delete it/ })).getByRole('button', { name: 'Delete' }))

    const trigger = screen.getByRole('button', { name: 'Delete a' })
    expect(trigger).toHaveAttribute('aria-disabled', 'true')
    await user.click(trigger)
    expect(screen.queryByRole('dialog', { name: /Delete it/ })).not.toBeInTheDocument()
    await act(async () => finish())

    expect(screen.queryByRole('button', { name: 'Delete a' })).not.toBeInTheDocument()
    expect(focusTarget()).toHaveFocus()
  })
})

describe('Modal', () => {
  it('ignores backdrop clicks and closes on Escape', async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    render(<Modal title="Edit" onClose={onClose}><input aria-label="Name" /></Modal>)

    await user.click(screen.getByRole('dialog').parentElement!)
    expect(onClose).not.toHaveBeenCalled()

    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('offers no × and ignores Escape without onClose, so only its content can close it', async () => {
    const user = userEvent.setup()
    render(<Modal title="Key"><button>Done</button></Modal>)

    await user.keyboard('{Escape}')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument()
  })

  it('keeps focus inside when a disabled button or its blank space is clicked', async () => {
    const user = userEvent.setup()
    render(<main tabIndex={-1}><Modal title="Edit"><input aria-label="Name" /><button disabled>Create</button></Modal></main>)

    await user.click(screen.getByRole('button', { name: 'Create' }))

    expect(screen.getByRole('dialog')).toContainElement(document.activeElement as HTMLElement)
  })

  it.each([['Shift+Tab', '{Shift>}{Tab}{/Shift}'], ['Tab', '{Tab}']])('keeps %s inside after a click on its blank space', async (_, keys) => {
    const user = userEvent.setup()
    render(<main tabIndex={-1}><button>Behind</button><Modal title="Edit"><input aria-label="Name" /></Modal></main>)

    await user.click(screen.getByRole('heading', { name: 'Edit' }))
    await user.keyboard(keys)

    expect(screen.getByRole('dialog')).toContainElement(document.activeElement as HTMLElement)
  })

  it('takes and keeps focus itself when nothing inside is focusable', async () => {
    const user = userEvent.setup()
    render(<><button>Behind</button><Modal title="Working"><p>Please wait</p></Modal></>)

    await user.tab()

    expect(screen.getByRole('dialog')).toHaveFocus()
  })
})

describe('Escape', () => {
  const Nested = ({ onOuterClose }: { onOuterClose: () => void }) => {
    const [inner, setInner] = useState(true)
    return (
      <Modal title="Outer" onClose={onOuterClose}>
        <ConfirmButton confirm="Delete it?" onConfirm={vi.fn()} />
        <Combobox aria-label="Channel" value="" onChange={vi.fn()} options={[{ value: 'c1', label: '#general' }]} />
        {inner && <Modal title="Inner" onClose={() => setInner(false)}><button>Ok</button></Modal>}
      </Modal>
    )
  }

  it('closes only the topmost layer', async () => {
    const user = userEvent.setup()
    const onOuterClose = vi.fn()
    render(<Nested onOuterClose={onOuterClose} />)

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog', { name: 'Inner' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog', { name: 'Delete it?' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('combobox', { name: 'Channel' }))
    expect(screen.getByRole('listbox')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()

    expect(onOuterClose).not.toHaveBeenCalled()
    await user.keyboard('{Escape}')
    expect(onOuterClose).toHaveBeenCalledOnce()
  })
})

describe('SplitView', () => {
  it('shows the placeholder on narrow screens when nothing is selected', () => {
    render(<SplitView list={<p>list</p>} detail={null} placeholder={<p>fleet</p>} onBack={vi.fn()} />)
    expect(screen.getByText('fleet').closest('.hidden')).toBeNull()
  })
})

describe('Field', () => {
  const email = false as boolean
  it('labels the one control its conditional children render, and describes it with the hint and error', () => {
    render(
      <Field label="Target" hint="Who gets it" error="Required">
        {email && <Input type="email" />}
        {!email && <Input type="text" />}
      </Field>,
    )
    const input = screen.getByRole('textbox', { name: 'Target' })
    expect(input).toHaveAccessibleDescription('Who gets it Required')
    expect(input).toHaveAttribute('aria-invalid', 'true')
  })
})

describe('Button', () => {
  it('does not submit its form unless it is a submit button', async () => {
    const onSubmit = vi.fn((e: { preventDefault: () => void }) => e.preventDefault())
    render(<form onSubmit={onSubmit}><Button>Plain</Button><Button type="submit">Save</Button></form>)
    await userEvent.click(screen.getByRole('button', { name: 'Plain' }))
    expect(onSubmit).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSubmit).toHaveBeenCalledOnce()
  })
})

describe('Fieldset', () => {
  it('names the group by its legend, describes it with the hint and error, and disables its controls', () => {
    render(<Fieldset legend="Scopes" hint="Pick some" error="Pick at least one" disabled><input type="checkbox" aria-label="read" /></Fieldset>)
    const group = screen.getByRole('group', { name: 'Scopes' })
    expect(group).toHaveAccessibleDescription('Pick some Pick at least one')
    expect(screen.getByRole('checkbox', { name: 'read' })).toBeDisabled()
  })
})

describe('CopyButton', () => {
  it.each([
    ['works', { writeText: vi.fn().mockResolvedValue(undefined) }, 'Copied'],
    ['is missing, as on plain http', undefined, 'Copy failed'],
  ])('says so when the clipboard %s', async (_, clipboard, outcome) => {
    const user = userEvent.setup()
    Object.defineProperty(navigator, 'clipboard', { value: clipboard, configurable: true })
    render(<CopyButton text="abc" />)
    await user.click(screen.getByRole('button', { name: 'Copy' }))
    expect(await screen.findByRole('button', { name: outcome })).toBeInTheDocument()
  })
})

describe('useActionNotice', () => {
  const Harness = ({ action }: { action: () => Promise<unknown> }) => {
    const { run, notice } = useActionNotice()
    return <>{notice}<button onClick={() => run(action, 'Sync queued')}>Go</button></>
  }

  it.each([
    [() => Promise.reject(new Error('Workspace is paused')), 'alert', 'Workspace is paused'],
    [() => Promise.resolve(), 'status', 'Sync queued'],
  ])('shows the outcome of an action', async (action, role, text) => {
    render(<Harness action={action} />)
    await act(() => userEvent.setup().click(screen.getByRole('button', { name: 'Go' })))
    expect(screen.getByRole(role)).toHaveTextContent(text)
  })

  it.each([
    ['a success goes', () => Promise.resolve(), 'status', false],
    ['an error stays', () => Promise.reject(new Error('Workspace is paused')), 'alert', true],
  ])('floating, %s after a few seconds', async (_, action, role, stays) => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const Floating = () => {
      const { run, notice } = useActionNotice({ floating: true })
      return <>{notice}<button onClick={() => run(action, 'Sync queued')}>Go</button></>
    }
    render(<Floating />)
    await act(() => userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: 'Go' })))

    await act(() => vi.advanceTimersByTimeAsync(6000))

    expect(screen.queryByRole(role) !== null).toBe(stays)
    vi.useRealTimers()
  })

  it('floating, a repeated success gets its own few seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let run: ReturnType<typeof useActionNotice>['run'] = async () => true
    const Floating = () => {
      const actions = useActionNotice({ floating: true })
      run = actions.run
      return <>{actions.notice}</>
    }
    render(<Floating />)
    await act(async () => { await run(() => Promise.resolve(), 'Saved') })
    await act(() => vi.advanceTimersByTimeAsync(3000))

    await act(async () => { await run(() => Promise.resolve(), 'Saved') })
    await act(() => vi.advanceTimersByTimeAsync(3000))
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    await act(() => vi.advanceTimersByTimeAsync(2500))

    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    vi.useRealTimers()
  })

  it.each<[string, (user: ReturnType<typeof userEvent.setup>) => Promise<void>]>([
    ['focused', user => user.tab({ shift: true })],
    ['hovered', user => user.hover(screen.getByRole('status'))],
  ])('floating, a success stays while %s, and a dismiss from it returns focus', async (_, hold) => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const Floating = () => {
      const { run, notice } = useActionNotice({ floating: true })
      return <>{notice}<button onClick={() => run(() => Promise.resolve(), 'Sync queued')}>Go</button></>
    }
    render(<Floating />)
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    await act(() => user.click(screen.getByRole('button', { name: 'Go' })))
    await act(() => hold(user))

    await act(() => vi.advanceTimersByTimeAsync(6000))
    expect(screen.getByRole('status')).toHaveTextContent('Sync queued')
    screen.getByRole('button', { name: 'Dismiss' }).focus()
    await act(() => user.keyboard('{Enter}'))

    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Go' })).toHaveFocus()
    vi.useRealTimers()
  })
})

describe('Tabs', () => {
  const Harness = () => {
    const [value, setValue] = useState('a')
    const options = [{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }, { value: 'c', label: 'C' }]
    return <Tabs label="T" options={options} value={value} onChange={setValue}>panel {value}</Tabs>
  }

  it.each([
    ['{ArrowRight}', 'B'],
    ['{ArrowLeft}', 'C'],
    ['{ArrowRight}{ArrowRight}{ArrowRight}', 'A'],
    ['{End}', 'C'],
    ['{End}{Home}', 'A'],
  ])('moves selection and focus with %s and labels the panel by the selected tab', async (keys, name) => {
    const user = userEvent.setup()
    render(<Harness />)
    await user.tab()
    await user.keyboard(keys)
    const tab = screen.getByRole('tab', { name })
    expect(tab).toHaveFocus()
    expect(tab).toHaveAttribute('aria-selected', 'true')
    expect(screen.getAllByRole('tab').filter(t => t.tabIndex === 0)).toEqual([tab])
    expect(screen.getByRole('tabpanel', { name })).toHaveTextContent(`panel ${name.toLowerCase()}`)
  })

  it('scrolls the selected tab into view on mount and on change', () => {
    const scroll = vi.spyOn(Element.prototype, 'scrollIntoView')
    const options = [{ value: 'a', label: 'A' }, { value: 'z', label: 'Z' }]
    const { rerender } = render(<Tabs label="T" options={options} value="z" onChange={vi.fn()} />)
    expect(scroll.mock.contexts.at(-1)).toBe(screen.getByRole('tab', { name: 'Z' }))
    rerender(<Tabs label="T" options={options} value="a" onChange={vi.fn()} />)
    expect(scroll.mock.contexts.at(-1)).toBe(screen.getByRole('tab', { name: 'A' }))
    scroll.mockRestore()
  })

  it.each([
    [{}, 'A', [], null],
    [{ count: 0 }, 'A', [], null],
    [{ count: 3 }, 'A (3)', ['3'], null],
    [{ problem: '1 failing' }, 'A has problems', ['!'], '1 failing'],
    [{ count: 3, problem: '1 failing' }, 'A (3), has problems', ['3', '!'], '1 failing'],
  ])('badges a tab with %o', (extra, name, badges, description) => {
    render(<Tabs label="T" options={[{ value: 'a', label: 'A', ...extra }]} value="a" onChange={vi.fn()} />)
    const tab = screen.getByRole('tab', { name })
    expect(tab.getAttribute('title')).toBe(description)
    expect(['3', '!'].filter(text => within(tab).queryByText(text))).toEqual(badges)
  })
})

describe('useUnsavedGuard', () => {
  const Editor = ({ dirty }: { dirty: boolean }) => {
    const { dialog } = useUnsavedGuard(dirty, 'Discard edits?')
    const [, setParams] = useSearchParams()
    return (
      <>
        <Link to="/other">Leave</Link>
        <button onClick={() => setParams({ file: 'a' })}>Same path</button>
        {dialog}
      </>
    )
  }
  const renderEditor = (dirty: boolean) => {
    const router = createMemoryRouter([
      { path: '/edit', element: <Editor dirty={dirty} /> },
      { path: '/other', element: <p>Other page</p> },
    ], { initialEntries: ['/edit'] })
    render(<RouterProvider router={router} />)
    return userEvent.setup()
  }

  it('asks before leaving with unsaved changes, and stays on cancel', async () => {
    const user = renderEditor(true)
    await user.click(screen.getByText('Leave'))
    expect(screen.getByText('Discard edits?')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByText('Other page')).not.toBeInTheDocument()
    expect(screen.getByText('Leave')).toBeInTheDocument()
  })

  it('leaves once the discard is confirmed', async () => {
    const user = renderEditor(true)
    await user.click(screen.getByText('Leave'))
    await user.click(screen.getByRole('button', { name: 'Discard' }))
    expect(screen.getByText('Other page')).toBeInTheDocument()
  })

  it('does not interfere when clean', async () => {
    const clean = renderEditor(false)
    await clean.click(screen.getByText('Leave'))
    expect(screen.getByText('Other page')).toBeInTheDocument()
  })

  it('lets in-page query changes through while dirty', async () => {
    const user = renderEditor(true)
    await user.click(screen.getByText('Same path'))
    expect(screen.queryByText('Discard edits?')).not.toBeInTheDocument()
  })
})

describe('Row', () => {
  it('groups its actions under the row title so repeated buttons are told apart', () => {
    render(
      <MemoryRouter>
        <List>
          <Row title="Work mail" actions={<Button>Pause</Button>} />
          <Row title="Home mail" actions={<Button>Pause</Button>} />
        </List>
      </MemoryRouter>,
    )
    const group = screen.getByRole('group', { name: 'Actions for Home mail' })
    expect(within(group).getByRole('button', { name: 'Pause' })).toBeInTheDocument()
  })
})

describe('NewTabLink', () => {
  it.each([
    ['an external href', { href: 'https://example.com' }, 'https://example.com'],
    ['an app route', { to: '/keys' }, '/keys'],
  ])('opens %s in a new tab and says so, to eyes and to screen readers', (_, target, href) => {
    render(<MemoryRouter><NewTabLink {...target}>Docs</NewTabLink></MemoryRouter>)
    const link = screen.getByRole('link', { name: /^Docs/ })
    expect(link).toHaveAttribute('href', href)
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    expect(link).toHaveAccessibleName('Docs (opens in a new tab)')
    expect(link.querySelector('svg[aria-hidden="true"]')).not.toBeNull()
  })
})

describe('MultiSelect', () => {
  const options = [{ value: '1', label: 'Ann Lee' }, { value: '2', label: 'Bob Ray' }]

  it.each([
    ['filters the options itself', undefined, ['Ann Lee']],
    ['shows every option when the parent searches', vi.fn(), ['Ann Lee', 'Bob Ray']],
  ])('%s', async (_, onQueryChange, shown) => {
    const user = userEvent.setup()
    render(<MultiSelect aria-label="People" options={options} value={[]} onChange={vi.fn()} onQueryChange={onQueryChange} />)

    await user.type(screen.getByRole('combobox', { name: 'People' }), 'ann')

    expect(screen.getAllByRole('option').map(o => o.textContent)).toEqual(shown)
  })

  it('tells the parent the query, and that it cleared on pick', async () => {
    const user = userEvent.setup()
    const onQueryChange = vi.fn()
    render(<MultiSelect aria-label="People" options={options} value={[]} onChange={vi.fn()} onQueryChange={onQueryChange} />)

    await user.type(screen.getByRole('combobox', { name: 'People' }), 'b')
    await user.click(screen.getByRole('option', { name: 'Bob Ray' }))

    expect(onQueryChange.mock.calls.map(c => c[0])).toEqual(['b', ''])
  })

  it('closes its list when Tab moves focus out', async () => {
    const user = userEvent.setup()
    render(<><MultiSelect aria-label="People" options={options} value={[]} onChange={vi.fn()} /><input aria-label="Next" /></>)

    await user.click(screen.getByRole('combobox', { name: 'People' }))
    expect(screen.getByRole('listbox')).toBeInTheDocument()
    await user.tab()

    expect(screen.getByRole('textbox', { name: 'Next' })).toHaveFocus()
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'People' })).not.toHaveAttribute('aria-controls')
  })
})

describe.each([
  ['MultiSelect', (opts: { value: string; label: string }[]) => <MultiSelect aria-label="Pick" options={opts} value={[]} onChange={vi.fn()} />],
  ['Combobox', (opts: { value: string; label: string }[]) => <Combobox aria-label="Pick" options={opts} value="" onChange={vi.fn()} />],
])('%s keyboard highlight', (_name, renderPicker) => {
  it('scrolls the highlighted option into view', async () => {
    const scrolled: string[] = []
    const original = Element.prototype.scrollIntoView
    Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this.textContent ?? '') }
    const user = userEvent.setup()
    render(renderPicker(Array.from({ length: 12 }, (_, i) => ({ value: String(i), label: `Option ${i}` }))))

    await user.click(screen.getByRole('combobox', { name: 'Pick' }))
    for (let i = 0; i < 10; i++) await user.keyboard('{ArrowDown}')
    Element.prototype.scrollIntoView = original

    expect(scrolled.at(-1)).toBe('Option 10')
  })
})

describe('Page document title', () => {
  it.each([
    [<Page title="Jobs" />, 'Jobs · Memory'],
    [<Page title={<>Run <b>ok</b></>} documentTitle="Run 7" />, 'Run 7 · Memory'],
    [<Page title={<b>Unnamed</b>} />, 'Memory'],
  ])('sets the tab title to %#', (page, expected) => {
    document.title = 'Stale'
    render(<MemoryRouter>{page}</MemoryRouter>)
    expect(document.title).toBe(expected)
  })
})
