package websearch

import "net/http"

// SearchResult represents a single web search result.
type SearchResult struct {
	URL     string `json:"url"`
	Title   string `json:"title"`
	Snippet string `json:"snippet"`
	PageAge string `json:"page_age,omitempty"`
}

// SearchRequest describes a web search to perform.
type SearchRequest struct {
	Query          string
	MaxResults     int    // defaults to defaultMaxResults if <= 0
	ProxyURL       string // optional HTTP proxy URL
	ObserveRequest func(string, *http.Request, func(*http.Request) (*http.Response, error)) (*http.Response, error)
}

func (r SearchRequest) send(provider string, req *http.Request, client *http.Client) (*http.Response, error) {
	if r.ObserveRequest != nil {
		return r.ObserveRequest(provider, req, client.Do)
	}
	return client.Do(req)
}

// SearchResponse holds the results of a web search.
type SearchResponse struct {
	Results []SearchResult
	Query   string // the query that was actually executed
}

const defaultMaxResults = 5

// Provider type identifiers.
const (
	ProviderTypeBrave     = "brave"
	ProviderTypeTavily    = "tavily"
	ProviderTypeExa       = "exa"
	ProviderTypeSearchAPI = "searchapi"
)
