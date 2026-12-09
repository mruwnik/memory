import { useState, useEffect, useCallback, useRef } from 'react'
import { useBooks, Book } from '@/hooks/useBooks'
import { Badge, EmptyState, ErrorState, List, LoadingState, Notice, Pager, RefreshButton, Row, Section } from '@/components/shared/ui'
import { useSourcesContext } from '../context'
import { FileButton, uploadEach, useLoadError } from '../shared'
import { fileUrl } from '@/utils/files'

const PAGE_SIZE = 50

export const BooksPanel = () => {
  const { listBooks, uploadBook } = useBooks()
  const [books, setBooks] = useState<Book[]>([])
  const [page, setPage] = useState(0)
  const [loading, setLoading] = useState(true)
  const { error, reloadError, loadSucceeded, loadFailed } = useLoadError()
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [uploadSuccess, setUploadSuccess] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const { refreshCounts } = useSourcesContext()
  const loadBooks = useCallback(async () => {
    try {
      const data = await listBooks({ limit: PAGE_SIZE, offset: page * PAGE_SIZE })
      setBooks(data)
      loadSucceeded()
    } catch (e) {
      loadFailed(e, 'Failed to load books')
    } finally {
      setLoading(false)
      refreshCounts()
    }
  }, [listBooks, refreshCounts, page, loadSucceeded, loadFailed])

  useEffect(() => { loadBooks() }, [loadBooks])

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files
    if (!files || files.length === 0) return

    setUploading(true)
    setUploadError(null)
    setUploadSuccess(null)

    try {
      const { uploaded, failed } = await uploadEach(Array.from(files), uploadBook)
      if (uploaded) setUploadSuccess(`${uploaded} book(s) uploaded and queued for processing`)
      setUploadError(failed)
    } finally {
      loadBooks()
      setUploading(false)
      if (fileInputRef.current) {
        fileInputRef.current.value = ''
      }
    }
  }

  if (loading) return <LoadingState />
  if (error) return <ErrorState message={error} onRetry={loadBooks} />

  return (
    <Section
      title="Books"
      description="Ebooks by title"
      actions={<>
        <RefreshButton onClick={loadBooks} />
        <FileButton inputRef={fileInputRef} label="Upload books" busy={uploading}
          accept=".epub,.pdf,.mobi,.azw,.azw3" multiple onChange={handleUpload} />
      </>}
    >
      {reloadError && <Notice tone="error" onRetry={loadBooks}>Couldn't refresh the books: {reloadError}</Notice>}
      {uploadError && <Notice tone="error">{uploadError}</Notice>}
      {uploadSuccess && <Notice tone="success">{uploadSuccess}</Notice>}

      {books.length === 0 && page === 0 ? (
        <EmptyState message="No books indexed yet" actionLabel="Upload books" onAction={() => fileInputRef.current?.click()} />
      ) : (
        <List>
          {books.map(book => (
            <Row
              key={book.id}
              title={book.file_path
                ? <a href={`${fileUrl(book.file_path)}?download=true`} title="Download book" className="text-primary hover:underline">{book.title}</a>
                : book.title}
              badges={book.tags?.map(tag => <Badge key={tag}>{tag}</Badge>)}
              meta={[
                book.author && `by ${book.author}`,
                book.publisher && `Publisher: ${book.publisher}`,
                book.total_pages && `${book.total_pages} pages`,
                book.section_count > 0 && `${book.section_count} sections`,
                book.language && `Language: ${book.language}`,
              ]}
            />
          ))}
        </List>
      )}
      {(page > 0 || books.length === PAGE_SIZE) && (
        <Pager page={page} hasMore={books.length === PAGE_SIZE} onPage={setPage} />
      )}
    </Section>
  )
}

export default BooksPanel
