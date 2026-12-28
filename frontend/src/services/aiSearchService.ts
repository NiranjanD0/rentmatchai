import { apiRequest, jsonBody } from './apiClient';

export interface ParsedSearchFilters {
  intent: 'search' | 'compare' | 'rent_trends' | 'visit_questions';
  localities: string[];
  city?: string | null;
  cities?: string[];
  bedrooms?: number | null;
  budget_min?: number | null;
  budget_max?: number | null;
  furnishing_status?: 'furnished' | 'semi-furnished' | 'unfurnished' | null;
  property_type?: 'apartment' | 'house' | 'studio' | 'pg' | 'room' | 'other' | null;
  landmark?: string | null;
  property_name?: string | null;
  keywords: string[];
}

export interface VisitQuestionCandidate {
  id: string;
  title: string;
  location: string;
  price: string;
}

export interface VisitQuestionsBlock {
  property_id?: string | null;
  property_title?: string | null;
  shortlisted: boolean;
  questions: string[];
  candidates?: VisitQuestionCandidate[];
}

export interface PropertyMatchCard {
  id: string;
  title: string;
  price: string;
  monthly_rent: number;
  location: string;
  locality?: string | null;
  city: string;
  beds: string;
  bedrooms: number;
  furnishing_status?: string | null;
  property_type: string;
  matchScore: number;
  semanticScore?: number | null;
  badge?: string | null;
  match_reasons?: string[];
  is_near_miss?: boolean;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
  created_at?: string;
  parsed_filters?: ParsedSearchFilters | null;
  properties?: PropertyMatchCard[];
  visit_questions?: VisitQuestionsBlock | null;
  applied_min_match_score?: number;
  highest_available_score?: number | null;
  suggested_threshold?: number | null;
  suggested_match_count?: number;
  near_miss_properties?: PropertyMatchCard[];
  source_query?: string;
}

export type HistoryCategory = 'Today' | 'Yesterday' | 'Previous 7 Days' | 'Older';

export interface HistoryItem {
  id: string;
  title: string;
  preview_prompt: string;
  category: HistoryCategory;
  timestamp: string;
  created_at: string;
  updated_at: string;
}

export interface SearchSessionDetail extends HistoryItem {
  messages: ChatMessage[];
}

export interface AISearchQueryResponse {
  session: HistoryItem;
  user_message: ChatMessage;
  assistant_message: ChatMessage;
  applied_min_match_score: number;
  highest_available_score?: number | null;
  suggested_threshold?: number | null;
  suggested_match_count: number;
  near_miss_properties?: PropertyMatchCard[];
}

export const AISearchService = {
  async query(
    token: string,
    query: string,
    sessionId?: string | null,
    propertyId?: string | null,
    minMatchScore?: number,
  ): Promise<AISearchQueryResponse> {
    const body: Record<string, unknown> = {
      query,
      session_id: sessionId || null,
      property_id: propertyId || null,
    };
    if (minMatchScore !== undefined) {
      body.min_match_score = minMatchScore;
    }
    return apiRequest<AISearchQueryResponse>('/ai-search/query', {
      method: 'POST',
      token,
      ...jsonBody(body),
    });
  },

  async listHistory(token: string, search?: string): Promise<HistoryItem[]> {
    const params = search?.trim() ? `?q=${encodeURIComponent(search.trim())}` : '';
    return apiRequest<HistoryItem[]>(`/ai-search/history${params}`, {
      token,
    });
  },

  async getSession(token: string, sessionId: string): Promise<SearchSessionDetail> {
    return apiRequest<SearchSessionDetail>(`/ai-search/history/${encodeURIComponent(sessionId)}`, {
      token,
    });
  },

  async saveSession(token: string, title: string, previewPrompt: string): Promise<HistoryItem> {
    return apiRequest<HistoryItem>('/ai-search/history', {
      method: 'POST',
      token,
      ...jsonBody({
        title,
        preview_prompt: previewPrompt,
      }),
    });
  },

  async deleteSession(token: string, sessionId: string): Promise<void> {
    await apiRequest<void>(`/ai-search/history/${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
      token,
    });
  },

  async clearHistory(token: string): Promise<void> {
    await apiRequest<void>('/ai-search/history', {
      method: 'DELETE',
      token,
    });
  },
};
