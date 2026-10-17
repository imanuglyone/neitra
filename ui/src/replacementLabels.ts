import type { Category, Finding } from './types'

const replacementNames: Record<Category, string> = {
  email: 'ПОЧТА',
  phone: 'ТЕЛЕФОН',
  inn: 'ИНН',
  snils: 'СНИЛС',
  person: 'ФИО',
  address: 'АДРЕС',
  passport: 'ПАСПОРТ',
  birthdate: 'ДАТА РОЖДЕНИЯ',
  account: 'СЧЁТ',
  organization: 'ОРГАНИЗАЦИЯ',
  ogrn: 'ОГРН',
  kpp: 'КПП',
  document: 'ДОКУМЕНТ',
  vehicle: 'ТРАНСПОРТ',
  ip: 'IP-АДРЕС',
  url: 'ССЫЛКА',
}

/** Assign stable labels in analysis order, including findings later kept or filtered out. */
export function buildReplacementLabels(
  findings: readonly Finding[],
  sourceTexts: readonly string[],
): ReadonlyMap<string, string> {
  const nextNumber = new Map<Category, number>()
  const labelsByValue = new Map<Category, Map<string, string>>()
  const labelsById = new Map<string, string>()

  for (const finding of findings) {
    let categoryLabels = labelsByValue.get(finding.category)
    if (!categoryLabels) {
      categoryLabels = new Map<string, string>()
      labelsByValue.set(finding.category, categoryLabels)
    }

    const repeatedLabel = categoryLabels.get(finding.value)
    if (repeatedLabel !== undefined) {
      labelsById.set(finding.id, repeatedLabel)
      continue
    }

    let number = nextNumber.get(finding.category) ?? 1
    let label = `[${replacementNames[finding.category]} ${number}]`
    while (sourceTexts.some(text => text.includes(label))) {
      number += 1
      label = `[${replacementNames[finding.category]} ${number}]`
    }

    nextNumber.set(finding.category, number + 1)
    categoryLabels.set(finding.value, label)
    labelsById.set(finding.id, label)
  }

  return labelsById
}
