import { FilterInput } from './FilterInput'
import { CollectionMetadata } from '@/types/mcp'
import { Fields, getCommonFields, getModalityFields } from './filterFields'
import { Disclosure, Field } from '@/components/shared/ui'

const formatFieldLabel = (field: string): string =>
    field.replace(/_/g, ' ').replace(/^\w/, l => l.toUpperCase())

interface DynamicFiltersProps {
    schemas: Record<string, CollectionMetadata>
    selectedModalities: string[]
    filters: Record<string, any>
    onFilterChange: (field: string, value: any) => void
}

export const DynamicFilters = ({
    schemas,
    selectedModalities,
    filters,
    onFilterChange
}: DynamicFiltersProps) => {
    const commonFields = getCommonFields(schemas)
    const modalityFields = getModalityFields(schemas, selectedModalities, commonFields)

    if (commonFields.length === 0 && Object.keys(modalityFields).length === 0) {
        return null
    }

    const renderFields = (fields: Fields) => (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {fields.map(([field, fieldConfig]) => (
                <Field key={field} label={formatFieldLabel(field)}>
                    <FilterInput
                        field={field}
                        fieldConfig={fieldConfig}
                        value={filters[field]}
                        onChange={onFilterChange}
                    />
                </Field>
            ))}
        </div>
    )

    return (
        <div className="space-y-4">
            <h3 className="text-sm font-medium text-slate-700">Filters</h3>
            <div className="space-y-3">
                {commonFields.length > 0 && (
                    <Disclosure summary="Document properties" open>
                        {renderFields(commonFields)}
                    </Disclosure>
                )}

                {Object.entries(modalityFields).map(([modality, fields]) => (
                    <Disclosure key={modality} summary={`${formatFieldLabel(modality)} specific`}>
                        {renderFields(fields)}
                    </Disclosure>
                ))}
            </div>
        </div>
    )
}
