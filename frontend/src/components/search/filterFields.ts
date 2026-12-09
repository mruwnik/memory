import { CollectionMetadata, SchemaArg } from '@/types/mcp'

export type Fields = [string, SchemaArg][]

// Tags have their own pickers in the search form.
const TAG_FILTERS = new Set(['tags', 'exclude_tags'])
const filtersOf = (metadata: CollectionMetadata): Fields =>
    Object.entries(metadata.filters).filter(([name]) => !TAG_FILTERS.has(name))

// With a single collection every filter is shared, which says nothing; keep them under that collection.
export const getCommonFields = (schemas: Record<string, CollectionMetadata>): Fields => {
    const [first, ...rest] = Object.values(schemas)
    if (!rest.length) return []
    return filtersOf(first).filter(([name]) => rest.every(metadata => name in metadata.filters))
}

export const getModalityFields = (schemas: Record<string, CollectionMetadata>, selectedModalities: string[], common: Fields): Record<string, Fields> => {
    const commonNames = new Set(common.map(([name]) => name))
    return Object.fromEntries(
        selectedModalities
            .filter(modality => schemas[modality])
            .map(modality => [modality, filtersOf(schemas[modality]).filter(([name]) => !commonNames.has(name))] as const)
            .filter(([, fields]) => fields.length > 0)
    )
}

// What the form shows is what a search sends: a value left in a hidden field would narrow it unseen.
export const shownFilterNames = (schemas: Record<string, CollectionMetadata>, selectedModalities: string[]): Set<string> => {
    const common = getCommonFields(schemas)
    const byModality = Object.values(getModalityFields(schemas, selectedModalities, common))
    return new Set([common, ...byModality].flat().map(([name]) => name))
}
