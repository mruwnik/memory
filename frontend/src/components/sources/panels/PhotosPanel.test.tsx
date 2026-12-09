import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderWithUser, screen, waitFor } from '@/test/utils'
import { mockResponse } from '@/test/utils'

const apiCall = vi.fn()
const deletePhoto = vi.fn()

vi.mock('@/hooks/useAuth', () => ({
  SERVER_URL: '',
  useAuth: () => ({ apiCall }),
}))

vi.mock('@/hooks/useSources', () => ({
  useSources: () => ({ deletePhoto }),
}))

import { PhotosPanel } from './PhotosPanel'

const photo = (over: Record<string, unknown> = {}) => ({
  id: 1,
  filename: 'beach.jpg',
  file_path: 'photos/beach.jpg',
  exif_taken_at: '2024-06-01T12:00:00Z',
  camera: 'Pixel 8',
  tags: [],
  mime_type: 'image/jpeg',
  ...over,
})

// apiCall router keyed by endpoint substring
const routePhotos = (photos: unknown[], uploadInit?: { ok: boolean; json?: unknown }) => {
  apiCall.mockImplementation(async (endpoint: string) => {
    if (endpoint.startsWith('/photos?')) return mockResponse({ json: photos })
    if (endpoint === '/photos/upload') {
      return mockResponse(uploadInit ?? { ok: true, json: {} })
    }
    return mockResponse({ json: {} })
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  routePhotos([])
  deletePhoto.mockResolvedValue(undefined)
})

describe('PhotosPanel - load states', () => {
  it('shows loading first', () => {
    apiCall.mockReturnValue(new Promise(() => {}))
    renderWithUser(<PhotosPanel />)
    expect(screen.getByText('Loading...')).toBeInTheDocument()
  })

  it('shows empty state when no photos', async () => {
    renderWithUser(<PhotosPanel />)
    expect(await screen.findByText('No photos indexed yet')).toBeInTheDocument()
  })

  it('pages through photos with Next', async () => {
    routePhotos(Array.from({ length: 100 }, (_, i) => photo({ id: i, filename: `p${i}.jpg` })))
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('p0.jpg')

    await user.click(screen.getByRole('button', { name: 'Next' }))

    await waitFor(() => expect(apiCall.mock.calls.map(c => c[0]).filter(e => e.startsWith('/photos?'))).toEqual([
      '/photos?limit=100&offset=0',
      '/photos?limit=100&offset=100',
    ]))
  })

  it('shows error state when fetch is not ok and retries', async () => {
    apiCall.mockResolvedValueOnce(mockResponse({ ok: false, status: 500 }))
    const { user } = renderWithUser(<PhotosPanel />)
    expect(await screen.findByText('Failed to fetch photos')).toBeInTheDocument()

    routePhotos([])
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('No photos indexed yet')).toBeInTheDocument()
  })

  it('renders a populated photo grid with filename, camera and date', async () => {
    routePhotos([photo(), photo({ id: 2, filename: 'cat.png', camera: null })])
    renderWithUser(<PhotosPanel />)
    expect(await screen.findByText('beach.jpg')).toBeInTheDocument()
    expect(screen.getByText('cat.png')).toBeInTheDocument()
    expect(screen.getByText('Pixel 8')).toBeInTheDocument()
  })

  it('loads the image from its file with the name encoded', async () => {
    routePhotos([photo({ file_path: 'photos/#1 at 100%.jpg' })])
    renderWithUser(<PhotosPanel />)
    expect(await screen.findByRole('img', { name: 'beach.jpg' })).toHaveAttribute('src', '/files/photos/%231%20at%20100%25.jpg')
  })

  it('omits the image element when file_path is null', async () => {
    routePhotos([photo({ file_path: null })])
    renderWithUser(<PhotosPanel />)
    await screen.findByText('beach.jpg')
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
  })
})

describe('PhotosPanel - upload flow', () => {
  it('keeps the grid and reports in a notice when a reload fails', async () => {
    routePhotos([photo()])
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('beach.jpg')
    apiCall.mockResolvedValue(mockResponse({ status: 500, json: {} }))
    await user.click(screen.getByRole('button', { name: /Refresh/ }))

    expect(await screen.findByText(/Couldn't refresh the photos/)).toBeInTheDocument()
    expect(screen.getByText('beach.jpg')).toBeInTheDocument()
  })

  it('uploads each selected file and shows a success banner then reloads', async () => {
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('No photos indexed yet')

    const input = document.querySelector('input[type="file"]') as HTMLInputElement
    const f1 = new File(['a'], 'a.jpg', { type: 'image/jpeg' })
    const f2 = new File(['b'], 'b.jpg', { type: 'image/jpeg' })
    await user.upload(input, [f1, f2])

    expect(await screen.findByText('2 photo(s) uploaded successfully')).toBeInTheDocument()
    const uploadCalls = apiCall.mock.calls.filter(c => c[0] === '/photos/upload')
    expect(uploadCalls).toHaveLength(2)
    expect(uploadCalls[0][1]).toMatchObject({ method: 'POST' })
    expect(uploadCalls[0][1].body).toBeInstanceOf(FormData)
  })

  it('uploads past a failed file, names it with the reason, and reloads', async () => {
    apiCall.mockImplementation(async (endpoint: string, init?: RequestInit) => {
      if (endpoint.startsWith('/photos?')) return mockResponse({ json: [] })
      const file = (init!.body as FormData).get('file') as File
      if (file.name === 'big.jpg') return mockResponse({ ok: false, status: 413, text: '<html>Request Entity Too Large</html>' })
      if (file.name === 'odd.jpg') return mockResponse({ ok: false, status: 400, json: { detail: 'Invalid file type' } })
      return mockResponse({ json: {} })
    })
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('No photos indexed yet')

    const input = document.querySelector('input[type="file"]') as HTMLInputElement
    await user.upload(input, ['big.jpg', 'a.jpg', 'odd.jpg'].map(name => new File(['a'], name, { type: 'image/jpeg' })))

    expect(await screen.findByText('Not uploaded: big.jpg (Upload failed (413)); odd.jpg (Invalid file type)')).toBeInTheDocument()
    expect(screen.getByText('1 photo(s) uploaded successfully')).toBeInTheDocument()
    expect(apiCall.mock.calls.filter(c => c[0] === '/photos/upload')).toHaveLength(3)
    expect(apiCall.mock.calls.filter(c => c[0].startsWith('/photos?'))).toHaveLength(2)
  })
})

describe('PhotosPanel - delete flow', () => {
  beforeEach(() => routePhotos([photo()]))

  it('opens confirm dialog and deletes on confirm, removing the photo', async () => {
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('beach.jpg')

    await user.click(screen.getByRole('button', { name: 'Delete photo' }))
    expect(screen.getByText('Are you sure you want to delete "beach.jpg"?')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(deletePhoto).toHaveBeenCalledWith(1))
    await waitFor(() => expect(screen.queryByText('beach.jpg')).not.toBeInTheDocument())
  })

  it('cancels deletion without calling deletePhoto', async () => {
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('beach.jpg')

    await user.click(screen.getByRole('button', { name: 'Delete photo' }))
    await user.click(screen.getByRole('button', { name: 'Cancel' }))

    expect(deletePhoto).not.toHaveBeenCalled()
    expect(screen.getByText('beach.jpg')).toBeInTheDocument()
  })

  it('shows a delete failure inline, closes the dialog and keeps the grid', async () => {
    deletePhoto.mockRejectedValueOnce(new Error('delete blew up'))
    const { user } = renderWithUser(<PhotosPanel />)
    await screen.findByText('beach.jpg')

    await user.click(screen.getByRole('button', { name: 'Delete photo' }))
    await user.click(screen.getByRole('button', { name: 'Confirm' }))

    expect(await screen.findByText('delete blew up')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByText('beach.jpg')).toBeInTheDocument()
  })
})
