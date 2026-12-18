"""
UI Renderer for Service App REST APIs

This module handles rendering of service app UIs by discovering their /ui endpoint
and dynamically rendering tables, forms, and other UI elements based on the REST API responses.
"""
import logging
from html import escape
from typing import Dict, List, Any, Optional
from urllib.parse import quote
import httpx
from datetime import datetime


def _esc(value: Any) -> str:
    """HTML-escape any value (text and quoted attribute values). T-0033: every
    key, value, id and name an App returns goes through this before it is put
    in the HTML the dashboard inserts as is."""
    return escape(str(value), quote=True)


class UIRenderer:
    """Renders service app UIs from REST API endpoints.

    The HTML it returns is inserted by the dashboard without further escaping,
    so everything that comes from the App is escaped here (see `_esc`).
    """
    
    def __init__(self):
        self.logger = logging.getLogger("latarnia.ui_renderer")

    def _app_url(self, base_url: str, *segments: Any) -> Optional[str]:
        """The App's `{base_url}/api/{segment}/...` URL, or None to send nothing.

        `resource` and `item_id` come from the caller's request, so each segment
        is percent-encoded as one path segment (`?`, `#` and `%` cannot change
        the path or add a query). A segment that is empty, `.`, `..` or contains
        `/` is refused: a client resolves the dot segments, and an App server
        decodes `%2F` back to `/`, so either would leave `/api/{resource}`.
        """
        parts = [str(segment) for segment in segments]
        if any(part in ("", ".", "..") or "/" in part for part in parts):
            self.logger.warning(f"Refused a UI API request: unusable path segment in {parts!r}")
            return None
        return f"{base_url}/api/" + "/".join(quote(part, safe="") for part in parts)
    
    async def discover_ui_resources(self, base_url: str,
                                    headers: Optional[Dict[str, str]] = None) -> Optional[List[str]]:
        """
        Discover available UI resources from a service app's /ui endpoint
        
        Args:
            base_url: Base URL of the service app (e.g., http://localhost:8100)
            headers: Optional request headers (the caller's X-Latarnia-* identity)
            
        Returns:
            List of resource names or None if /ui endpoint doesn't exist
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(f"{base_url}/ui", headers=headers, timeout=5.0)
                if response.status_code == 200:
                    resources = response.json()
                    if isinstance(resources, list):
                        self.logger.info(f"Discovered UI resources from {base_url}: {resources}")
                        return resources
                return None
        except Exception as e:
            self.logger.debug(f"No /ui endpoint found at {base_url}: {e}")
            return None
    
    async def fetch_resource_list(self, base_url: str, resource: str,
                                  headers: Optional[Dict[str, str]] = None) -> Optional[List[Dict[str, Any]]]:
        """
        Fetch a list of items from a resource endpoint
        
        Args:
            base_url: Base URL of the service app
            resource: Resource name (e.g., "messages", "files")
            headers: Optional request headers (the caller's X-Latarnia-* identity)
            
        Returns:
            List of resource items or None on error
        """
        url = self._app_url(base_url, resource)
        if url is None:
            return None
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers=headers, timeout=10.0)
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data, list):
                        return data
                return None
        except Exception as e:
            self.logger.error(f"Failed to fetch {resource} from {base_url}: {e}")
            return None
    
    async def fetch_resource_detail(self, base_url: str, resource: str, item_id: Any,
                                    headers: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
        """
        Fetch details for a specific resource item
        
        Args:
            base_url: Base URL of the service app
            resource: Resource name
            item_id: ID of the specific item
            headers: Optional request headers (the caller's X-Latarnia-* identity)
            
        Returns:
            Resource item details or None on error
        """
        url = self._app_url(base_url, resource, item_id)
        if url is None:
            return None
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers=headers, timeout=10.0)
                if response.status_code == 200:
                    return response.json()
                return None
        except Exception as e:
            self.logger.error(f"Failed to fetch {resource}/{item_id} from {base_url}: {e}")
            return None
    
    def render_table_html(self, data: List[Dict[str, Any]], resource_name: str) -> str:
        """
        Render a list of items as an HTML table
        
        Args:
            data: List of resource items
            resource_name: Name of the resource for display
            
        Returns:
            HTML string for the table
        """
        if not data:
            return f'<div class="alert alert-info">No {_esc(resource_name)} found</div>'
        
        # Get all unique keys from all items
        all_keys = set()
        for item in data:
            all_keys.update(item.keys())
        
        # Sort keys, put 'id' first if it exists
        keys = sorted(all_keys)
        if 'id' in keys:
            keys.remove('id')
            keys.insert(0, 'id')
        
        # Build table HTML
        parts = ['<div class="table-responsive"><table class="table table-sm table-hover">']
        parts.append('<thead class="table-light"><tr>')
        
        for key in keys:
            display_name = key.replace('_', ' ').title()
            parts.append(f'<th>{_esc(display_name)}</th>')
        
        parts.append('</tr></thead><tbody>')
        
        for item in data:
            item_id = item.get('id', '')
            parts.append(f'<tr data-item-id="{_esc(item_id)}" style="cursor:pointer">')
            for key in keys:
                value = item.get(key, '')
                formatted_value = self._format_value(key, value)
                parts.append(f'<td>{formatted_value}</td>')
            parts.append('</tr>')
        
        parts.append('</tbody></table></div>')
        return ''.join(parts)
    
    def render_detail_html(self, data: Dict[str, Any], resource_name: str) -> str:
        """Render a single resource item as an HTML detail view."""
        if not data:
            return f'<div class="alert alert-info">No {_esc(resource_name)} detail found</div>'

        parts = ['<div class="card"><div class="card-body">']
        parts.append('<dl class="row mb-0">')

        for key, value in data.items():
            display_name = key.replace('_', ' ').title()
            # Render nested lists (e.g. events, tags) as sub-tables
            if isinstance(value, list) and value and isinstance(value[0], dict):
                formatted = self.render_table_html(value, key)
            elif isinstance(value, list):
                formatted = ', '.join(_esc(v) for v in value) if value else '<span class="text-muted">None</span>'
            else:
                formatted = self._format_value(key, value)
            parts.append(f'<dt class="col-sm-3">{_esc(display_name)}</dt><dd class="col-sm-9">{formatted}</dd>')

        parts.append('</dl></div></div>')
        return ''.join(parts)

    def _format_value(self, key: str, value: Any) -> str:
        """Format a value for display based on its key name and type.

        Returns HTML: whatever comes from the App is escaped here.
        """
        if value is None:
            return '<span class="text-muted">N/A</span>'
        
        # Handle date fields (unix timestamp or ISO string)
        if 'date' in key.lower() or 'time' in key.lower() or key.endswith('_at'):
            if isinstance(value, (int, float)):
                # Unix timestamp
                try:
                    dt = datetime.fromtimestamp(value)
                    return _esc(dt.strftime('%Y-%m-%d %H:%M:%S'))
                except:
                    return _esc(value)
            elif isinstance(value, str):
                # Try to parse ISO date
                try:
                    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    return _esc(dt.strftime('%Y-%m-%d %H:%M:%S'))
                except:
                    return _esc(value)
        
        # Handle image fields
        if key.startswith('img_') or key.endswith('_image') or key == 'image':
            if isinstance(value, str) and (value.startswith('http') or value.startswith('data:')):
                return f'<img src="{_esc(value)}" alt="{_esc(key)}" style="max-width: 100px; max-height: 100px;" class="img-thumbnail">'
        
        # Handle boolean
        if isinstance(value, bool):
            return '✅' if value else '❌'
        
        # Handle arrays
        if isinstance(value, list):
            if len(value) == 0:
                return '<span class="text-muted">Empty</span>'
            return f'<span class="badge bg-secondary">{len(value)} items</span>'
        
        # Handle objects
        if isinstance(value, dict):
            return f'<span class="badge bg-info">{len(value)} fields</span>'
        
        # Default: convert to string and truncate if too long (truncate, then escape)
        str_value = str(value)
        if len(str_value) > 100:
            return f'<span title="{_esc(str_value)}">{_esc(str_value[:100])}...</span>'
        
        return _esc(str_value)


# Global instance
ui_renderer = UIRenderer()
