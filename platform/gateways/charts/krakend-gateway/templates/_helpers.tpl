{{/*
Build the KrakenD document as YAML. Callers pipe it through fromYaml and
toPrettyJson so the ConfigMap is valid JSON without hand-written commas.
*/}}
{{- define "krakend.configDict" -}}
{{- $gw := .Values.gateway -}}
{{- if not $gw.name -}}
{{- fail "gateway.name is required" -}}
{{- end -}}
{{- if not $gw.host -}}
{{- fail "gateway.host is required" -}}
{{- end -}}
{{- if not $gw.apiId -}}
{{- fail "gateway.apiId is required" -}}
{{- end -}}
{{- if not $gw.defaultBackend -}}
{{- fail "gateway.defaultBackend is required" -}}
{{- end -}}
{{- $entra := default (dict) $gw.entra -}}
{{- $krakendName := default $gw.name $gw.krakendName -}}
{{- $endpoints := list -}}
{{- $needsBearer := false -}}
{{- $jwksEndpoint := dict
  "endpoint" "/.well-known/jwks.json"
  "method" "GET"
  "output_encoding" "no-op"
  "extra_config" (dict
    "modifier/lua-proxy" (dict
      "sources" (list "/etc/krakend/jwks.lua")
      "allow_open_libs" true
      "post" "local r = response.load(); local body = merged_jwks(); r:body(body); r:statusCode(200); r:headers('Content-Type', 'application/json'); r:headers('Content-Length', tostring(#body)); r:isComplete(true)"
    )
  )
  "backend" (list (dict
    "url_pattern" "/__health"
    "host" (list "http://127.0.0.1:8080")
    "encoding" "no-op"
  ))
-}}
{{- $endpoints = append $endpoints $jwksEndpoint -}}
{{- range .Values.routes -}}
  {{- $r := . -}}
  {{- $authMode := default "dual" $r.auth -}}
  {{- if not (has $authMode (list "none" "token" "entra" "dual")) -}}
  {{- fail (printf "route %s has unknown auth %s" $r.endpoint $authMode) -}}
  {{- end -}}
  {{- $backendHost := default $gw.defaultBackend $r.backendHost -}}
  {{- $backendUrl := default $r.endpoint $r.backendUrl -}}
  {{- $apiId := default $gw.apiId $r.apiId -}}
  {{- $role := default (default "" $entra.defaultRole) $r.role -}}
  {{- $methods := list (default "GET" $r.method) -}}
  {{- if $r.methods -}}
    {{- $methods = $r.methods -}}
  {{- end -}}
  {{- range $method := $methods -}}
    {{- $inputHeaders := list "User" "X-Customer" "Token" "X-Request-ID" -}}
    {{- if or (eq $authMode "entra") (eq $authMode "dual") -}}
      {{- $inputHeaders = list "User" "X-Customer" "Token" "Authorization" "X-Request-ID" -}}
      {{- $needsBearer = true -}}
    {{- end -}}
    {{- $endpointDict := dict
      "endpoint" $r.endpoint
      "method" $method
      "output_encoding" "no-op"
      "backend" (list (dict
        "url_pattern" $backendUrl
        "method" $method
        "host" (list $backendHost)
        "encoding" "no-op"
      ))
    -}}
    {{- if ne $authMode "none" -}}
      {{- $_ := set $endpointDict "input_headers" $inputHeaders -}}
      {{- $extraConfig := dict -}}
      {{- $audiences := list -}}
      {{- if or (eq $authMode "token") (eq $authMode "dual") -}}
        {{- $audiences = append $audiences $apiId -}}
      {{- end -}}
      {{- if or (eq $authMode "entra") (eq $authMode "dual") -}}
        {{- if not $entra.appId -}}
          {{- fail (printf "gateway.entra.appId must be set for route %s with auth mode %s" $r.endpoint $authMode) -}}
        {{- end -}}
        {{- if not $entra.tenantId -}}
          {{- fail (printf "gateway.entra.tenantId must be set for route %s with auth mode %s" $r.endpoint $authMode) -}}
        {{- end -}}
        {{- if not $role -}}
          {{- fail (printf "gateway.entra.defaultRole or route.role must be set for route %s with auth mode %s" $r.endpoint $authMode) -}}
        {{- end -}}
        {{- $audiences = append $audiences (printf "api://%s" $entra.appId) -}}
        {{- $audiences = append $audiences $entra.appId -}}
      {{- end -}}
      {{- if eq $authMode "token" -}}
        {{- $_ := set $extraConfig "auth/validator" (dict
          "alg" "RS256"
          "auth_header_name" "Token"
          "jwk_url" "http://127.0.0.1:8080/.well-known/jwks.json"
          "disable_jwk_security" true
          "cache" true
          "cache_duration" 60
          "audience" $audiences
          "issuer" (printf "https://%s" $gw.host)
          "propagate_claims" (list (list "sub" "X-Customer"))
          "failed_jwk_key_cooldown" "10s"
        ) -}}
        {{- $_ := set $extraConfig "validation/cel" (list (dict
          "check_expr" "size(req_headers['User']) == 1 && size(req_headers['X-Customer']) == 1 && req_headers['User'][0] == req_headers['X-Customer'][0]"
        )) -}}
      {{- else -}}
        {{- $_ := set $extraConfig "auth/validator" (dict
          "alg" "RS256"
          "jwk_url" "http://127.0.0.1:8080/.well-known/jwks.json"
          "disable_jwk_security" true
          "cache" true
          "cache_duration" 60
          "failed_jwk_key_cooldown" "10s"
          "audience" $audiences
          "propagate_claims" (list
            (list "sub" "X-Customer")
            (list "iss" "X-Token-Issuer")
            (list "azp" "X-Client-Id")
            (list "appid" "X-Client-Id-v1")
          )
        ) -}}
        {{- $_ := set $extraConfig "modifier/lua-endpoint" (dict
          "pre" (printf "local c = ctx.load(); local iss = c:headers('X-Token-Issuer'); if iss == 'https://login.microsoftonline.com/%s/v2.0' or iss == 'https://sts.windows.net/%s/' then local user = c:headers('User'); if user ~= nil and user ~= '' then c:headers('X-Customer', user) end end;" $entra.tenantId $entra.tenantId)
        ) -}}
        {{- $celChecks := list (dict
          "check_expr" "size(req_headers['User']) == 1 && size(req_headers['X-Customer']) == 1 && req_headers['User'][0] == req_headers['X-Customer'][0]"
        ) -}}
        {{- if eq $authMode "entra" -}}
          {{- $celChecks = append $celChecks (dict "check_expr" (printf "(JWT.iss == 'https://login.microsoftonline.com/%s/v2.0' || JWT.iss == 'https://sts.windows.net/%s/') && has(JWT.roles) && '%s' in JWT.roles" $entra.tenantId $entra.tenantId $role)) -}}
        {{- else -}}
          {{- $celChecks = append $celChecks (dict "check_expr" (printf "JWT.iss == 'https://%s' || ((JWT.iss == 'https://login.microsoftonline.com/%s/v2.0' || JWT.iss == 'https://sts.windows.net/%s/') && has(JWT.roles) && '%s' in JWT.roles)" $gw.host $entra.tenantId $entra.tenantId $role)) -}}
        {{- end -}}
        {{- $_ := set $extraConfig "validation/cel" $celChecks -}}
      {{- end -}}
      {{- $_ := set $endpointDict "extra_config" $extraConfig -}}
    {{- end -}}
    {{- $endpoints = append $endpoints $endpointDict -}}
  {{- end -}}
{{- end -}}
{{- $root := dict
  "version" 4
  "name" $krakendName
  "port" 8080
  "timeout" "5s"
  "endpoints" $endpoints
-}}
{{- if $needsBearer -}}
  {{- $_ := set $root "extra_config" (dict
    "modifier/lua-endpoint" (dict
      "pre" "local c = ctx.load(); local tok = c:headers('Token'); local auth = c:headers('Authorization'); if tok ~= nil and tok ~= '' and (auth == nil or auth == '') then c:headers('Authorization', 'Bearer ' .. tok) end;"
    )
  ) -}}
{{- end -}}
{{- $root | toYaml -}}
{{- end -}}

{{- define "krakend.config" -}}
{{- include "krakend.configDict" . | fromYaml | toPrettyJson -}}
{{- end -}}

{{- define "krakend.fullname" -}}
{{- .Values.gateway.name -}}
{{- end -}}
