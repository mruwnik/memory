import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderWithRouter, screen, waitFor, within } from '@/test/utils'
import userEvent from '@testing-library/user-event'
import type { Deadline } from '@/hooks/useDeadlines'
import Deadlines from './Deadlines'

const listDeadlines = vi.fn()
const getAttachments = vi.fn()
const createDeadline = vi.fn()
const updateDeadline = vi.fn()
const deleteDeadline = vi.fn()
const detachItem = vi.fn()
const hasScope = vi.fn()

vi.mock('@/hooks/useDeadlines', () => ({
  useDeadlines: () => ({ listDeadlines, getAttachments, createDeadline, updateDeadline, deleteDeadline, detachItem }),
}))
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ hasScope }) }))

const makeDeadline = (o: Partial<Deadline> = {}): Deadline => ({
  id: 1, title: 'Grant', date: '2099-01-15', description: null, priority: null, owner_id: null,
  project_id: null, sensitivity: 'basic', creator_id: 1, tags: [], attachment_ids: [], ...o,
})

beforeEach(() => {
  vi.clearAllMocks()
  listDeadlines.mockResolvedValue([])
  hasScope.mockReturnValue(true)
})

describe('Deadlines page', () => {
  it('lists deadlines with their priority and description', async () => {
    listDeadlines.mockResolvedValue([makeDeadline({ priority: 'urgent', description: 'Final draft' })])
    renderWithRouter(<Deadlines />)

    expect(await screen.findByText('Grant')).toBeInTheDocument()
    expect(screen.getByText('urgent')).toBeInTheDocument()
    expect(screen.getByText('Final draft')).toBeInTheDocument()
  })

  it('reloads the wider window when the range changes', async () => {
    renderWithRouter(<Deadlines />)
    await screen.findByText(/No deadlines/)

    await userEvent.setup().click(screen.getByRole('button', { name: 'Next year' }))

    await waitFor(() => expect(listDeadlines).toHaveBeenLastCalledWith({ days: 365, includePast: false }))
  })

  it('hides every change for a user without write access', async () => {
    hasScope.mockImplementation((s: string) => s === 'organizer')
    listDeadlines.mockResolvedValue([makeDeadline({ attachment_ids: [3] })])
    renderWithRouter(<Deadlines />)
    await screen.findByText('Grant')

    expect(screen.queryByRole('button', { name: 'New deadline' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument()
  })

  it('creates a deadline from the form', async () => {
    const user = userEvent.setup()
    renderWithRouter(<Deadlines />)
    await screen.findByText(/No deadlines/)

    await user.click(screen.getByRole('button', { name: 'New deadline' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Title/), 'Visa')
    await user.type(within(dialog).getByLabelText(/Date/), '2099-03-01')
    await user.click(within(dialog).getByRole('button', { name: 'Create' }))

    await waitFor(() => expect(createDeadline).toHaveBeenCalledWith(
      { title: 'Visa', date: '2099-03-01', priority: '', description: '', tags: [] }))
    expect(listDeadlines).toHaveBeenCalledTimes(2)
  })

  it('shows attached items on demand and detaches one', async () => {
    const user = userEvent.setup()
    listDeadlines.mockResolvedValue([makeDeadline({ attachment_ids: [3] })])
    getAttachments.mockResolvedValue([{ id: 3, modality: 'doc', title: 'brief.pdf' }])
    renderWithRouter(<Deadlines />)

    await user.click(await screen.findByRole('button', { name: /1 attached item/ }))
    expect(await screen.findByText('brief.pdf')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Detach' }))

    await waitFor(() => expect(detachItem).toHaveBeenCalledWith(1, 3))
  })
})
