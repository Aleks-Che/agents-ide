import { request } from './client'
import type { ApiSchemas } from './generated'

export const templateAssistantApi = {
  send: (
    templateId: string,
    payload: ApiSchemas['TemplateAssistantRequest'],
    csrf: string,
    signal: AbortSignal,
  ) =>
    request<ApiSchemas['TemplateAssistantAnswer']>(
      `/assistance/templates/${templateId}/messages`,
      { method: 'POST', body: JSON.stringify(payload), signal },
      csrf,
    ),
}
