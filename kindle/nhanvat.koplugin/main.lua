--[[
Nhân vật (AI) - KOReader plugin
Bôi đen một cái tên -> nút "Nhân vật" -> cho biết người đó là ai / làm gì.
Hai chế độ:
  1) Quét cả sách MỘT LẦN (cần wifi, Tools > Nhân vật (AI) > Quét cả sách). Dữ liệu lưu cùng sách,
     sau đó tra cứu hoàn toàn OFFLINE, chỉ hiện phần tóm tắt tới chỗ đang đọc (không spoil).
  2) Chưa quét: tra trực tiếp bằng AI (cần wifi), chỉ gửi vài đoạn trích có tên đó.
Dùng lại API key mà plugin X-Ray đã lưu (hoặc đặt riêng trong settings/nhanvat.json).
]]

local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local LuaSettings = require("luasettings")
local NetworkMgr = require("ui/network/manager")
local TextViewer = require("ui/widget/textviewer")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local logger = require("logger")
local _ = require("gettext")

local json_ok, json = pcall(require, "json")
if not json_ok then
    local _r
    _r, json = pcall(require, "rapidjson")
end

local PLUGIN_DIR = (debug.getinfo(1, "S").source or ""):match("^@(.*)/[^/]*$") or "."

local LOOKBACK_CHOICES = { 40, 80, 150, 300 }
local PAGES_PER_CHUNK = 30   -- quét: mỗi đoạn ~30 trang
local MAX_CHUNK_BYTES = 110000
local MAX_PEOPLE = 400
local MAX_NOTES_SHOWN = 3
local MAX_SNIPPETS = 8
local SNIPPET_RADIUS = 350 -- bytes mỗi bên quanh chỗ tên xuất hiện

local NhanVat = WidgetContainer:extend{
    name = "nhanvat",
    is_doc_only = true,
}

-- ---------------------------------------------------------------- tiện ích

local function read_file(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local c = f:read("*a")
    f:close()
    return c
end

local function read_json(path)
    local c = read_file(path)
    if not c or c == "" then return nil end
    local ok, t = pcall(json.decode, c)
    if ok and type(t) == "table" then return t end
    return nil
end

local function merge(dst, src)
    if type(src) ~= "table" then return end
    for k, v in pairs(src) do
        if v ~= nil and v ~= "" then dst[k] = v end
    end
end

local function trim(s)
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

-- Chuẩn hóa tên bôi đen: bỏ dấu câu/ngoặc ở hai đầu, bỏ 's, gộp khoảng trắng.
local function normalize_name(s)
    if type(s) ~= "string" then return nil end
    s = s:gsub("%s+", " ")
    for _, q in ipairs({ "“", "”", "‘", "’", "…", "—", "–", "«", "»" }) do
        s = s:gsub(q, " ")
    end
    s = s:gsub("[%.,;:!%?%(%)%[%]\"']+%s*$", ""):gsub("^[%(%[\"']+", "")
    s = s:gsub("'s$", "")
    s = trim(s)
    if s == "" or #s > 80 then return nil end
    return s
end

-- Lùi vị trí byte i về đầu ký tự UTF-8.
local function utf8_floor(s, i)
    while i > 1 do
        local b = s:byte(i)
        if b and b >= 0x80 and b < 0xC0 then i = i - 1 else break end
    end
    return i
end

-- Tiến vị trí byte i tới hết ký tự UTF-8.
local function utf8_ceil(s, i)
    local n = #s
    while i < n do
        local b = s:byte(i + 1)
        if b and b >= 0x80 and b < 0xC0 then i = i + 1 else break end
    end
    return i
end

local function encode_cp(cp)
    if cp < 0x80 then return string.char(cp) end
    if cp < 0x800 then return string.char(0xC0 + math.floor(cp / 64), 0x80 + cp % 64) end
    if cp < 0x10000 then
        return string.char(0xE0 + math.floor(cp / 4096), 0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
    end
    return string.char(0xF0 + math.floor(cp / 262144), 0x80 + math.floor(cp / 4096) % 64,
        0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
end

local function lower_cp(cp)
    if cp >= 0x41 and cp <= 0x5A then return cp + 32 end
    if cp >= 0xC0 and cp <= 0xDE and cp ~= 0xD7 then return cp + 32 end
    if cp >= 0x100 and cp <= 0x137 and cp % 2 == 0 then return cp + 1 end
    if cp >= 0x14A and cp <= 0x177 and cp % 2 == 0 then return cp + 1 end
    if cp == 0x1A0 or cp == 0x1AF then return cp + 1 end          -- Ơ Ư
    if cp >= 0x1EA0 and cp <= 0x1EF8 and cp % 2 == 0 then return cp + 1 end -- Ạ..Ỹ
    return cp
end

-- string.lower không xử lý chữ hoa có dấu tiếng Việt (Đ, Ư, Ấ ...) nên tự viết.
local function lower_vi(s)
    if not s:find("[\128-\255]") then return s:lower() end
    local out, i, n = {}, 1, #s
    while i <= n do
        local b = s:byte(i)
        local cp, len
        if b < 0x80 then cp, len = b, 1
        elseif b < 0xE0 then cp, len = b % 32, 2
        elseif b < 0xF0 then cp, len = b % 16, 3
        else cp, len = b % 8, 4 end
        for k = 1, len - 1 do
            local c = s:byte(i + k) or 0x80
            cp = cp * 64 + (c % 64)
        end
        out[#out + 1] = encode_cp(lower_cp(cp))
        i = i + len
    end
    return table.concat(out)
end

local function find_all(text, needle)
    local res, init = {}, 1
    while #res < 500 do
        local s, e = text:find(needle, init, true)
        if not s then break end
        res[#res + 1] = { s = s, e = e }
        init = e + 1
    end
    return res
end

-- Tên đầy đủ -> thử từng từ (họ/tên) nếu không thấy nguyên cụm.
local function name_candidates(name)
    local cands, seen = { name }, { [name] = true }
    local words = {}
    for w in name:gmatch("%S+") do words[#words + 1] = w end
    if #words > 1 then
        for _, w in ipairs({ words[#words], words[1] }) do
            if #w >= 3 and not seen[w] then
                seen[w] = true
                cands[#cands + 1] = w
            end
        end
    end
    return cands
end

-- Trả về danh sách đoạn trích (chuỗi) quanh các lần xuất hiện của tên.
-- Giữ vài lần đầu + vài lần gần nhất để vừa biết nhân vật xuất hiện từ đâu, vừa biết tình hình mới nhất.
local function build_snippets(text, name)
    for _, cand in ipairs(name_candidates(name)) do
        local hits = find_all(text, cand)
        if #hits > 0 then
            local accepted, last_end = {}, -math.huge
            for _, h in ipairs(hits) do
                if h.s - last_end > SNIPPET_RADIUS then
                    accepted[#accepted + 1] = h
                    last_end = h.e
                end
            end
            local chosen = accepted
            if #accepted > MAX_SNIPPETS then
                chosen = {}
                for i = 1, 3 do chosen[#chosen + 1] = accepted[i] end
                for i = #accepted - 4, #accepted do chosen[#chosen + 1] = accepted[i] end
            end
            local out = {}
            for _, h in ipairs(chosen) do
                local a = utf8_floor(text, math.max(1, h.s - SNIPPET_RADIUS))
                local b = utf8_ceil(text, math.min(#text, h.e + SNIPPET_RADIUS))
                out[#out + 1] = (text:sub(a, b):gsub("%s+", " "))
            end
            return out, cand, #hits
        end
    end
    return {}, nil, 0
end

-- ---------------------------------------------------------------- cấu hình / key

local PROVIDER_ORDER = { "gemini", "claude", "chatgpt", "deepseek", "custom1", "custom2" }

function NhanVat:loadConfig()
    local sdir = DataStorage:getSettingsDir()
    local cfg, sources = {}, {}

    local candidates = {
        PLUGIN_DIR .. "/../xray.koplugin/xray_config.lua",
        DataStorage:getDataDir() .. "/plugins/xray.koplugin/xray_config.lua",
    }
    for _, p in ipairs(candidates) do
        local ok, t = pcall(dofile, p)
        if ok and type(t) == "table" then
            merge(cfg, t)
            sources[#sources + 1] = "xray_config.lua"
            break
        end
    end
    local backup = read_json(sdir .. "/xray/config_backup.json")
    if backup then merge(cfg, backup); sources[#sources + 1] = "xray/config_backup.json" end
    local own = read_json(sdir .. "/nhanvat.json")
    if own then merge(cfg, own); sources[#sources + 1] = "nhanvat.json" end

    local xsettings = read_json(sdir .. "/xray/settings.json") or {}
    cfg._primary_provider = type(xsettings.primary_ai) == "table" and xsettings.primary_ai.provider or nil
    cfg._sources = sources
    return cfg
end

local function provider_key(cfg, p) return cfg[p .. "_api_key"] end

-- Chọn provider + model nhanh (không dùng model "suy nghĩ" để tránh chậm).
function NhanVat:resolveProvider(cfg)
    local function has(p) local k = provider_key(cfg, p); return type(k) == "string" and k ~= "" end
    local chosen
    for _, p in ipairs({ cfg.provider, cfg._primary_provider, cfg.default_provider }) do
        if p and has(p) then chosen = p; break end
    end
    if not chosen then
        for _, p in ipairs(PROVIDER_ORDER) do
            if has(p) then chosen = p; break end
        end
    end
    if not chosen then return nil end

    local model = cfg.model
    local endpoint
    if chosen == "gemini" then
        model = model or cfg.gemini_secondary_model or "gemini-3.5-flash-lite"
    elseif chosen == "claude" then
        model = model or "claude-haiku-5-5"
        endpoint = "https://api.anthropic.com/v1/messages"
    elseif chosen == "chatgpt" then
        model = model or cfg.chatgpt_model or "gpt-4o-mini"
        endpoint = "https://api.openai.com/v1/chat/completions"
    elseif chosen == "deepseek" then
        model = model or "deepseek-flash"
        endpoint = "https://api.deepseek.com/chat/completions"
    else -- custom1 / custom2
        model = model or cfg[chosen .. "_model"]
        endpoint = cfg[chosen .. "_endpoint"]
        if not endpoint or endpoint == "" or not model or model == "" then
            return nil, "Slot " .. chosen .. " chưa đủ endpoint/model"
        end
    end

    local format = "openai"
    if chosen == "gemini" then format = "gemini"
    elseif chosen == "claude" then format = "anthropic"
    elseif chosen:find("^custom") then
        local f = cfg[chosen .. "_format"]
        if f == "anthropic" or (not f and endpoint:find("/messages", 1, true)) then format = "anthropic" end
    end
    return { provider = chosen, model = model, endpoint = endpoint, key = provider_key(cfg, chosen), format = format }
end

-- ---------------------------------------------------------------- gọi AI

local function build_request(p, system_text, user_text, opts)
    opts = opts or {}
    local url, headers, body
    if p.format == "gemini" then
        url = "https://generativelanguage.googleapis.com/v1beta/models/" .. p.model .. ":generateContent"
        headers = { ["Content-Type"] = "application/json", ["x-goog-api-key"] = p.key }
        body = json.encode({
            system_instruction = { parts = { { text = system_text } } },
            contents = { { role = "user", parts = { { text = user_text } } } },
            generationConfig = {
                temperature = 0.2,
                maxOutputTokens = opts.max_tokens or 700,
                responseMimeType = opts.json and "application/json" or nil,
            },
        })
    elseif p.format == "anthropic" then
        url = p.endpoint
        headers = { ["Content-Type"] = "application/json", ["anthropic-version"] = "2023-06-01" }
        if p.endpoint:find("api.anthropic.com", 1, true) then
            headers["x-api-key"] = p.key
        else
            headers["Authorization"] = "Bearer " .. p.key
        end
        body = json.encode({
            model = p.model,
            max_tokens = opts.max_tokens or 600,
            system = system_text,
            messages = { { role = "user", content = user_text } },
        })
    else
        url = p.endpoint
        headers = { ["Content-Type"] = "application/json", ["Authorization"] = "Bearer " .. p.key }
        body = json.encode({
            model = p.model,
            temperature = 0.2,
            max_tokens = opts.max_tokens,
            response_format = opts.json and { type = "json_object" } or nil,
            messages = {
                { role = "system", content = system_text },
                { role = "user", content = user_text },
            },
        })
    end
    headers["Content-Length"] = tostring(#body)
    return url, headers, body
end

local function parse_response(p, text)
    local ok, data = pcall(json.decode, text)
    if not ok or type(data) ~= "table" then return nil, "Phản hồi không đọc được" end
    if type(data.error) == "table" and data.error.message then return nil, tostring(data.error.message) end
    if type(data.error) == "string" then return nil, data.error end
    local out
    if p.format == "gemini" then
        local parts = data.candidates and data.candidates[1] and data.candidates[1].content
            and data.candidates[1].content.parts
        if parts then
            local t = {}
            for _, part in ipairs(parts) do
                if part.text and not part.thought then t[#t + 1] = part.text end
            end
            out = table.concat(t)
        end
    elseif p.format == "anthropic" then
        if type(data.content) == "table" then
            local t = {}
            for _, b in ipairs(data.content) do
                if b.type == "text" and b.text then t[#t + 1] = b.text end
            end
            out = table.concat(t)
        end
    else
        out = data.choices and data.choices[1] and data.choices[1].message
            and data.choices[1].message.content
    end
    if type(out) ~= "string" or trim(out) == "" then return nil, "AI không trả về nội dung" end
    return out
end

local function http_post_once(url, headers, body, t_block, t_total)
    local ltn12 = require("ltn12")
    local socketutil = require("socketutil")
    local sink = {}
    socketutil:set_timeout(t_block or 20, t_total or 45)
    local request = {
        url = url, method = "POST", headers = headers,
        source = ltn12.source.string(body),
        sink = socketutil.table_sink(sink),
    }
    local ok, a, b
    if url:find("^https://") then
        local https = require("ssl.https")
        ok, a, b = pcall(https.request, request)
        if not ok then -- một số bản KOReader chỉ chạy qua socket.http như plugin X-Ray
            local http = require("socket.http")
            ok, a, b = pcall(http.request, request)
        end
    else
        local http = require("socket.http")
        ok, a, b = pcall(http.request, request)
    end
    socketutil:reset_timeout()
    if not ok then return nil, "Lỗi mạng: " .. tostring(a) end
    local code = tonumber(b)
    local text = table.concat(sink)
    if not code then return nil, "Không kết nối được (" .. tostring(b or a) .. ")" end
    return code, text
end

-- 503 = máy chủ AI quá tải tạm thời: thử lại 1 lần sau 2 giây (khi quét còn tự thử lại nhiều lần nữa).
local function http_post(url, headers, body, t_block, t_total)
    local code, text = http_post_once(url, headers, body, t_block, t_total)
    if code == 503 then
        require("socket").sleep(2)
        code, text = http_post_once(url, headers, body, t_block, t_total)
    end
    return code, text
end

-- ---------------------------------------------------------------- lấy văn bản sách

function NhanVat:getBookInfo()
    local title, author = nil, nil
    pcall(function()
        local doc = self.ui.document
        local props = (doc and doc.getProps and doc:getProps()) or {}
        if props.title == nil and self.ui.doc_settings then
            props = self.ui.doc_settings:readSetting("doc_props") or props
        end
        title = props.display_title or props.title
        author = props.authors
    end)
    if not title or title == "" then
        local f = self.ui.document and self.ui.document.file or ""
        title = f:match("([^/]+)%.%w+$") or f
    end
    return title, author
end

-- Văn bản các trang start_page..end_page (gồm cả end_page).
function NhanVat:getRangeText(start_page, end_page)
    local ui = self.ui
    local doc = ui.document
    if not doc then return "" end
    local total = (doc.getPageCount and doc:getPageCount()) or end_page
    start_page = math.max(1, start_page)
    end_page = math.min(total, end_page)
    local text = ""

    if ui.rolling then
        local ok, res = pcall(function()
            local start_xp, end_xp
            if doc.getPageXPointer then
                start_xp = doc:getPageXPointer(start_page)
                end_xp = doc:getPageXPointer(math.min(total, end_page + 1))
            end
            if not end_xp then end_xp = doc:getXPointer() end
            if not start_xp then return "" end
            return doc:getTextFromXPointers(start_xp, end_xp) or ""
        end)
        if ok and type(res) == "string" then text = res end
    elseif doc.getPageText then
        local parts = {}
        for pg = start_page, end_page do
            local ok, pt = pcall(function() return doc:getPageText(pg) end)
            if ok and pt then
                if type(pt) == "table" then
                    local words = {}
                    for _, block in ipairs(pt) do
                        if type(block) == "table" then
                            for i = 1, #block do
                                local span = block[i]
                                if type(span) == "table" and span.word then words[#words + 1] = span.word end
                            end
                        end
                    end
                    pt = table.concat(words, " ")
                end
                parts[#parts + 1] = pt
            end
        end
        text = table.concat(parts, "\n")
    end
    return text
end

-- Văn bản từ (trang hiện tại - lookback) tới hết trang hiện tại. Không bao giờ vượt qua trang đang đọc.
function NhanVat:getContextText(lookback)
    local cur = (self.ui.getCurrentPage and self.ui:getCurrentPage()) or 1
    local text = self:getRangeText(math.max(1, cur - lookback), cur)
    if #text > 200000 then text = text:sub(-200000) end
    return text
end

-- ---------------------------------------------------------------- quét cả sách (nền)

local SCAN_GAP = 7  -- giây giữa 2 lần gọi: ~8 yêu cầu/phút, dưới hạn mức miễn phí của Gemini
local SCAN_SYSTEM = "Từ đoạn sau, liệt kê 2 loại, mỗi mục một dòng, không giải thích thêm.\n"
    .. "1) Nhân vật có tên riêng (người), dạng: P | Tên | công việc/vai trò/bộ phận và việc chính họ làm trong đoạn này (1-2 câu ngắn, tối đa 30 từ, tiếng Việt). Bỏ người chỉ nhắc thoáng qua, tối đa 20 người.\n"
    .. "2) Từ viết tắt (chữ in hoa từ 2 ký tự, ví dụ TSMC, EUV), dạng: A | VIẾT TẮT | nghĩa đầy đủ như sách ghi (tiếng Anh nguyên văn) - nó là gì, làm gì (tối đa 30 từ, tiếng Việt). Chỉ lấy nghĩa theo văn bản đoạn này; nếu đoạn không giải thích nghĩa đầy đủ thì bỏ qua. Tối đa 15 mục.\n"
    .. "Không có gì thì trả '-'."

-- Mỗi mục: { tên, ghi chú, kind }; kind = "a" (viết tắt) hoặc nil (người; dữ liệu cũ cũng là người).
local function parse_roster(text)
    local out = {}
    for raw in text:gmatch("[^\n]+") do
        local line = raw:gsub("^[%s%-%*]+", "")
        local kind
        local tag, rest = line:match("^([PpAa])%s*|%s*(.+)$")
        if tag and rest:find("|", 1, true) then
            line = rest
            if tag == "A" or tag == "a" then kind = "a" end
        end
        local name, note = line:match("^([^|]-)%s*|%s*(.-)%s*$")
        if name and #name > 0 and #name <= 60 and note and note ~= "" then
            out[#out + 1] = { (name:gsub("%*", "")), (note:gsub("%*", "")), kind }
        end
    end
    return out
end

-- "Kilby" khớp "Jack Kilby": tập từ của tên này nằm trong tên kia.
local function same_person(a, b)
    local function words(x) local t = {} for w in x:gmatch("%S+") do t[w] = true end return t end
    local function subset(x, y) for w in pairs(x) do if not y[w] then return false end end return true end
    local wa, wb = words(a), words(b)
    return subset(wa, wb) or subset(wb, wa)
end

function NhanVat:store()
    if not self._store then
        local f = (self.ui.document.file or "?"):gsub("[^%w]", "_"):sub(-100)
        self._store = LuaSettings:open(DataStorage:getSettingsDir() .. "/nhanvat_" .. f .. ".lua")
    end
    return self._store
end

-- Ranh giới phần = mục lục; phần nào dài quá thì cắt, phần quá ngắn thì gộp vào phần trước.
function NhanVat:buildPlan()
    local doc = self.ui.document
    local total = doc:getPageCount()
    local set = { [1] = true }
    local ok, toc = pcall(function() return doc:getToc() end)
    if ok and type(toc) == "table" then
        for _, it in ipairs(toc) do
            local pg = tonumber(it.page)
            if pg and pg >= 1 and pg <= total then set[pg] = true end
        end
    end
    local starts = {}
    for pg in pairs(set) do starts[#starts + 1] = pg end
    table.sort(starts)
    local plan = {}
    local function add(a, b)
        local last = plan[#plan]
        if last and (last.e - last.s + 1) + (b - a + 1) <= 8 then last.e = b
        else plan[#plan + 1] = { s = a, e = b } end
    end
    for i, a in ipairs(starts) do
        local b = (starts[i + 1] or total + 1) - 1
        while b - a + 1 > PAGES_PER_CHUNK do add(a, a + PAGES_PER_CHUNK - 1); a = a + PAGES_PER_CHUNK end
        add(a, b)
    end
    return plan, total
end

function NhanVat:scanPause()
    local sc = self._scan
    self._scan = nil
    if sc and sc.pid then pcall(require("ffi/util").terminateSubProcess, sc.pid) end
end

function NhanVat:onCloseDocument() self:scanPause(); self:setupStop() end

function NhanVat:scanFail(msg)
    self._scan, self._scan_err = nil, msg
    self:showError("Quét dừng: " .. msg .. "\nMở Tools > Nhân vật để tiếp tục.")
end

function NhanVat:scanOnResult(sc, out)
    local code, body = out:match("^(%w+)\n(.*)$")
    code = tonumber(code)
    local text, err
    if code == 200 then
        text, err = parse_response(sc.p, body)
        if not text and err == "AI không trả về nội dung" then text, err = "", nil end -- phần không có nhân vật
    end
    if text then
        local st = self:store()
        local chunks = st:readSetting("chunks") or {}
        chunks[#chunks + 1] = { pct = (sc.chunk.s - 1) / sc.total, n = parse_roster(text) }
        st:saveSetting("chunks", chunks)
        st:saveSetting("progress", { done = sc.i, n = #sc.plan, end_pct = sc.chunk.e / sc.total })
        pcall(function() st:flush() end)
        sc.i, sc.attempt, sc.note = sc.i + 1, 0, nil
        UIManager:scheduleIn(SCAN_GAP, function() self:scanNext(sc) end)
    elseif (code == 429 or (code and code >= 500 and code < 600)) and (sc.attempt or 0) < 6 then
        -- 429: hết hạn mức/phút; 5xx (hay gặp 503): máy chủ bận. Chờ rồi tự tải lại đúng phần đó.
        sc.attempt = (sc.attempt or 0) + 1
        sc.note = string.format("%s, thử lại %d/6", code == 429 and "hết hạn mức" or "máy chủ bận", sc.attempt)
        UIManager:scheduleIn(code == 429 and 45 or 20 * sc.attempt, function() self:scanNext(sc) end)
    elseif code == 401 or code == 403 then
        self:scanFail("API key sai hoặc không có quyền (" .. code .. "). Dùng 'Đặt API key mới (quét QR)'")
    else
        self:scanFail(code and ("lỗi " .. code) or "mất mạng hoặc quá thời gian")
    end
end

function NhanVat:scanNext(sc)
    if self._scan ~= sc then return end
    local chunk = sc.plan[sc.i]
    if not chunk then
        self._scan = nil
        UIManager:show(InfoMessage:new{ text = "Quét xong. Từ giờ tra tên nhân vật không cần mạng.", timeout = 5 })
        return
    end
    sc.chunk = chunk
    local text = self:getRangeText(chunk.s, chunk.e):sub(1, MAX_CHUNK_BYTES)
    if #text < 200 then -- phần chỉ có ảnh/trang trống
        self:store():saveSetting("progress", { done = sc.i, n = #sc.plan, end_pct = chunk.e / sc.total })
        sc.i = sc.i + 1
        return self:scanNext(sc)
    end
    local url, headers, body = build_request(sc.p, SCAN_SYSTEM, text, { max_tokens = 2500 })
    local ffiutil = require("ffi/util")
    local pid, fd = ffiutil.runInSubProcess(function(_, wfd)
        local code, resp = http_post(url, headers, body)
        ffiutil.writeToFD(wfd, tostring(code or "neterr") .. "\n" .. tostring(resp or ""), true)
    end, true)
    if not pid then return self:scanFail("không chạy được tiến trình nền") end
    sc.pid = pid
    local waited = 0
    local function poll()
        if self._scan ~= sc then return end
        waited = waited + 1
        local done = ffiutil.isSubProcessDone(pid)
        if not done and waited < 90 then return UIManager:scheduleIn(1, poll) end
        if not done then pcall(ffiutil.terminateSubProcess, pid) end
        sc.pid = nil
        self:scanOnResult(sc, done and ffiutil.readAllFromFD(fd) or "")
    end
    UIManager:scheduleIn(1, poll)
end

function NhanVat:scanStart()
    if self._scan then return end
    local p, perr = self:resolveProvider(self:loadConfig())
    if not p then return self:showError(perr or "Chưa tìm thấy API key (xem Tools > Nhân vật > Trạng thái).") end
    local plan, total = self:buildPlan()
    local prog = self:store():readSetting("progress")
    local i = 1
    while plan[i] and plan[i].e / total <= (prog and prog.end_pct or 0) + 1e-6 do i = i + 1 end
    local sc = { p = p, plan = plan, total = total, i = i }
    self._scan, self._scan_err = sc, nil
    local go = function() self:scanNext(sc) end
    if NetworkMgr:isOnline() then go() else NetworkMgr:runWhenOnline(go) end
end

function NhanVat:scanLabel()
    local prog = self:store():readSetting("progress")
    local done, n = prog and prog.done or 0, prog and prog.n or 0
    if self._scan then
        local k = n > 0 and math.floor(done / n * 10) or 0
        return string.format("Đang quét [%s%s] %d/%d%s - chạm để tạm dừng", ("#"):rep(k), ("-"):rep(10 - k), done, n,
            self._scan.note and (" (" .. self._scan.note .. ")") or "")
    elseif n > 0 and done >= n then
        return string.format("Đã quét xong %d/%d ✓", done, n)
    elseif n > 0 then
        return string.format("Tiếp tục quét %d/%d%s", done, n, self._scan_err and (" (" .. self._scan_err .. ")") or "")
    end
    return "Quét cả sách (1 lần, cần wifi)"
end

-- ---------------------------------------------------------------- dữ liệu nhúng trong EPUB

-- Đọc 1 file bên trong EPUB (zip). Thử thư viện zip của KOReader trước, rồi lệnh unzip của máy.
local function read_zip_entry(path, entry)
    local ok, data = pcall(function()
        local Archiver = require("ffi/archiver")
        local r = Archiver.Reader:new()
        if not r:open(path) then return nil end
        local d = r:extractToMemory(entry)
        r:close()
        return d
    end)
    if ok and type(data) == "string" and #data > 0 then return data end
    local q = function(x) return "'" .. tostring(x):gsub("'", "'\\''") .. "'" end
    local ok2, out = pcall(function()
        local h = io.popen("unzip -p " .. q(path) .. " " .. q(entry) .. " 2>/dev/null")
        if not h then return nil end
        local d = h:read("*a")
        h:close()
        return d
    end)
    if ok2 and type(out) == "string" and #out > 0 then return out end
    return nil
end

-- Web dịch (tuỳ chọn "Nhân vật") nhúng nhanvat.json vào EPUB. Không có thì trả nil, plugin chạy như cũ.
function NhanVat:embedded()
    if self._emb == nil then
        self._emb = false
        local file = self.ui.document and self.ui.document.file
        if type(file) == "string" and file:lower():match("%.epub$") then
            local raw = read_zip_entry(file, "nhanvat.json")
            if raw then
                local ok, d = pcall(json.decode, raw)
                if ok and type(d) == "table" and d.format == "nhanvat-embedded" and type(d.chunks) == "table" and #d.chunks > 0 then
                    self._emb = d.chunks
                end
            end
        end
    end
    return self._emb or nil
end

-- Tra từ dữ liệu quét: chỉ lấy các phần ở trước/đến vị trí đang đọc (không spoil). nil = chưa quét.
function NhanVat:lookupScanned(name)
    local chunks = {}
    for _, c in ipairs(self:embedded() or {}) do chunks[#chunks + 1] = c end
    for _, c in ipairs(self:store():readSetting("chunks") or {}) do chunks[#chunks + 1] = c end
    if #chunks == 0 then return nil end
    local cur = ((self.ui.getCurrentPage and self.ui:getCurrentPage()) or 1) / math.max(1, self.ui.document:getPageCount())
    local function abbr_key(x) return (lower_vi(x):gsub("[%.%s%-]", "")) end
    local q, qa = lower_vi(name), abbr_key(name)
    local pn, pshown, pseen = {}, nil, {}
    local an, ashown, aseen = {}, nil, {}
    for _, c in ipairs(chunks) do
        if c.pct <= cur then
            for _, e in ipairs(c.n) do
                if e[3] == "a" then
                    if abbr_key(e[1]) == qa then
                        ashown = ashown or e[1]
                        if not aseen[e[2]] then aseen[e[2]] = true; an[#an + 1] = e[2] end
                    end
                elseif same_person(q, lower_vi(e[1])) then
                    if not pshown or #e[1] > #pshown then pshown = e[1] end
                    if not pseen[e[2]] then pseen[e[2]] = true; pn[#pn + 1] = e[2] end
                end
            end
        end
    end
    local picked = {} -- vai trò ban đầu + các ghi chú gần nhất, tối đa MAX_NOTES_SHOWN
    if #pn > 0 then picked[1] = pn[1] end
    for i = math.max(2, #pn - (MAX_NOTES_SHOWN - 2)), #pn do picked[#picked + 1] = pn[i] end
    local apicked = {} -- viết tắt: định nghĩa đầu tiên + ghi chú mới nhất
    if #an > 0 then apicked[1] = an[1] end
    if #an > 1 then apicked[2] = an[#an] end
    return picked, pshown, #chunks, apicked, ashown
end

-- ---------------------------------------------------------------- đặt API key bằng QR

local SETUP_PROVIDERS = { gemini = true, claude = true, chatgpt = true, deepseek = true }
local SETUP_HTML = [[<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Nhân vật - API key</title>
<style>body{font-family:sans-serif;max-width:420px;margin:24px auto;padding:0 16px}select,input,button{width:100%;font-size:18px;padding:10px;margin:8px 0;box-sizing:border-box}</style></head><body>
<h3>Nhập API key cho Kindle</h3>
<select id="p"><option value="gemini">Google Gemini</option><option value="claude">Anthropic Claude</option><option value="chatgpt">OpenAI ChatGPT</option><option value="deepseek">DeepSeek</option></select>
<input id="k" placeholder="Dán API key vào đây" autocomplete="off">
<button onclick="go()">Lưu</button><p id="m"></p>
<script>function go(){var b=location.pathname.replace(/\/$/,'');fetch(b+'/save',{method:'POST',body:JSON.stringify({provider:document.getElementById('p').value,api_key:document.getElementById('k').value.trim()})}).then(function(r){return r.json()}).then(function(d){document.getElementById('m').textContent=d.ok?'Đã lưu. Nhìn lại Kindle.':'Lỗi: '+d.error}).catch(function(){document.getElementById('m').textContent='Không kết nối được Kindle'})}</script></body></html>]]

-- Mọi nơi X-Ray từng lưu key: xóa sau khi đã lưu key mới.
local function old_key_files()
    local sdir, ddir = DataStorage:getSettingsDir(), DataStorage:getDataDir()
    return {
        sdir .. "/xray/config_backup.json",
        PLUGIN_DIR .. "/../xray.koplugin/xray_config.lua",
        ddir .. "/plugins/xray.koplugin/xray_config.lua",
        sdir .. "/xray_key.txt", sdir .. "/xray/xray_key.txt",
        ddir .. "/xray_key.txt", "/mnt/us/xray_key.txt", "/mnt/onboard/xray_key.txt",
    }
end

-- shortcut: Kindle chặn kết nối vào; mở cổng như plugin SSH của KOReader (cần root), chưa thử trên máy thật.
local function firewall(port, open)
    local ok, Device = pcall(require, "device")
    if not (ok and Device.isKindle and Device:isKindle()) then return end
    local a = open and "-A" or "-D"
    pcall(os.execute, string.format("iptables %s INPUT -p tcp --dport %d -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT >/dev/null 2>&1", a, port))
    pcall(os.execute, string.format("iptables %s OUTPUT -p tcp --sport %d -m conntrack --ctstate ESTABLISHED -j ACCEPT >/dev/null 2>&1", a, port))
end

function NhanVat:saveKey(provider, key)
    if not SETUP_PROVIDERS[provider] then return nil, "nhà cung cấp không hợp lệ" end
    if type(key) ~= "string" or #key < 20 or #key > 400 or key:find("[^%w%-_%.]") then return nil, "key không hợp lệ" end
    local f = io.open(DataStorage:getSettingsDir() .. "/nhanvat.json", "w")
    if not f then return nil, "không ghi được file cấu hình" end
    f:write(json.encode({ provider = provider, [provider .. "_api_key"] = key }))
    f:close()
    local removed = 0
    for _, path in ipairs(old_key_files()) do if os.remove(path) then removed = removed + 1 end end
    self._scan_err = nil
    return removed
end

function NhanVat:setupStop()
    local su = self._setup
    self._setup = nil
    if not su then return end
    pcall(function() su.server:close() end)
    firewall(su.port, false)
    if su.dialog then pcall(function() UIManager:close(su.dialog) end) end
end

function NhanVat:setupHandle(su, client)
    client:settimeout(2)
    local method, path = (client:receive("*l") or ""):match("^(%u+)%s+(%S+)")
    local len = 0
    while true do
        local h = client:receive("*l")
        if not h or h == "" then break end
        len = tonumber(h:match("^[Cc]ontent%-[Ll]ength:%s*(%d+)")) or len
    end
    local function reply(code, ctype, body)
        client:send(string.format("HTTP/1.1 %s\r\nContent-Type: %s; charset=utf-8\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s",
            code, ctype, #body, body))
        client:close()
    end
    local base = "/" .. su.token
    if method == "GET" and (path == base or path == base .. "/") then
        return reply("200 OK", "text/html", SETUP_HTML)
    end
    if method == "POST" and path == base .. "/save" and len > 0 and len < 2000 then
        local ok, d = pcall(json.decode, client:receive(len) or "")
        local removed, err
        if ok and type(d) == "table" then removed, err = self:saveKey(d.provider, d.api_key) else err = "dữ liệu sai" end
        if not removed then return reply("400 Bad Request", "application/json", json.encode({ ok = false, error = err })) end
        reply("200 OK", "application/json", json.encode({ ok = true }))
        self:setupStop()
        UIManager:show(InfoMessage:new{ text = string.format("Đã lưu key (%s) và xóa %d file key cũ.", d.provider, removed), timeout = 6 })
        return
    end
    reply("404 Not Found", "text/plain", "")
end

function NhanVat:setupPoll(su)
    if self._setup ~= su then return end
    local client = su.server:accept()
    if client then pcall(function() self:setupHandle(su, client) end) end
    if self._setup == su then UIManager:scheduleIn(0.3, function() self:setupPoll(su) end) end
end

function NhanVat:setupShow(su, url)
    local Device = require("device")
    local Blitbuffer = require("ffi/blitbuffer")
    local Font = require("ui/font")
    local Geom = require("ui/geometry")
    local width = math.floor(math.min(Device.screen:getWidth(), Device.screen:getHeight()) * 0.8)
    local group = {}
    local ok_qr, QRWidget = pcall(require, "ui/widget/qrwidget")
    if ok_qr then
        local qr_size = math.floor(width * 0.55)
        local ok, qr = pcall(function() return QRWidget:new{ text = url, width = qr_size, height = qr_size } end)
        if ok and qr then
            group[#group + 1] = require("ui/widget/container/centercontainer"):new{
                dimen = Geom:new{ w = width, h = qr_size + 16 },
                require("ui/widget/container/framecontainer"):new{ background = Blitbuffer.COLOR_WHITE, padding = 6, bordersize = 1, margin = 0, qr },
            }
        end
    end
    group[#group + 1] = require("ui/widget/textboxwidget"):new{
        text = url .. "\n\n1. Điện thoại cùng wifi với Kindle.\n2. Quét mã QR (hoặc gõ địa chỉ trên).\n3. Chọn nhà cung cấp, dán key, bấm Lưu.",
        face = Font:getFace("cfont", 16), width = width, alignment = "center",
    }
    su.dialog = require("ui/widget/buttondialog"):new{
        _added_widgets = { require("ui/widget/verticalgroup"):new(group) },
        buttons = { { { text = "Hủy", callback = function() self:setupStop() end } } },
    }
    UIManager:show(su.dialog)
end

function NhanVat:setupStart()
    self:setupStop()
    local run = function()
        local socket = require("socket")
        local server, port
        for p = 8088, 8095 do
            server = socket.bind("*", p)
            if server then port = p; break end
        end
        if not server then return self:showError("Không mở được cổng 8088-8095.") end
        server:settimeout(0)
        firewall(port, true)
        math.randomseed(os.time())
        local su = { server = server, port = port, token = string.format("%04x%04x", math.random(0, 65535), math.random(0, 65535)) }
        self._setup = su
        local ip = NetworkMgr.getLocalIpAddress and NetworkMgr:getLocalIpAddress() or nil
        if not ip or ip == "" then
            local udp = socket.udp()
            pcall(function() udp:setpeername("8.8.8.8", 80) end)
            ip = udp:getsockname()
            udp:close()
        end
        local ok = pcall(self.setupShow, self, su, string.format("http://%s:%d/%s", ip or "?", port, su.token))
        if not ok then
            UIManager:show(InfoMessage:new{ text = string.format("Mở trên điện thoại:\nhttp://%s:%d/%s", ip or "?", port, su.token) })
        end
        self:setupPoll(su)
    end
    if NetworkMgr:isOnline() then run() else NetworkMgr:runWhenOnline(run) end
end

-- ---------------------------------------------------------------- bộ nhớ đệm

function NhanVat:cache()
    if not self._cache then
        self._cache = LuaSettings:open(DataStorage:getSettingsDir() .. "/nhanvat_cache.lua")
    end
    return self._cache
end

function NhanVat:cacheKey(name)
    local file = self.ui.document and self.ui.document.file or "?"
    return file .. "|" .. name:lower()
end

-- ---------------------------------------------------------------- luồng chính

function NhanVat:showResult(name, answer, subtitle, retry)
    local text = answer
    if subtitle then text = text .. "\n\n— " .. subtitle end
    local viewer
    local function build(with_buttons)
        local args = { title = name, text = text, width = nil, height = nil }
        if with_buttons then
            args.buttons_table = { {
                { text = "Tra lại", callback = function()
                    UIManager:close(viewer)
                    retry()
                end },
                { text = "Đóng", callback = function() UIManager:close(viewer) end },
            } }
        end
        return TextViewer:new(args)
    end
    local ok, v = pcall(build, true)
    if not ok then ok, v = pcall(build, false) end
    if ok then
        viewer = v
        UIManager:show(viewer)
    else
        UIManager:show(InfoMessage:new{ text = name .. "\n\n" .. text })
    end
end

function NhanVat:showError(msg)
    UIManager:show(InfoMessage:new{ text = msg, timeout = 8 })
end

function NhanVat:lookup(raw_name, force)
    local name = normalize_name(raw_name)
    if not name then
        return self:showError("Hãy bôi đen một tên ngắn (tối đa vài từ).")
    end

    if not force then
        local picked, shown, nchunks, apicked, ashown = self:lookupScanned(name)
        if picked then
            local retry = function() self:lookup(raw_name, true) end
            if #picked > 0 and #apicked > 0 then
                local txt = "1. " .. shown .. ": " .. table.concat(picked, "; ") .. ".\n\n2. " .. ashown .. ": " .. table.concat(apicked, "; ") .. "."
                return self:showResult(name, txt, "Từ dữ liệu quét, không cần mạng.", retry)
            elseif #apicked > 0 then
                return self:showResult(ashown, table.concat(apicked, "; ") .. ".", "Viết tắt, từ dữ liệu quét, không cần mạng.", retry)
            end
            if #picked == 0 then
                return self:showResult(name, "Chưa thấy trong phần đã đọc (theo dữ liệu quét).",
                    "Quét " .. nchunks .. " phần. Bấm 'Tra lại' để hỏi AI (cần wifi).", retry)
            end
            return self:showResult(shown, table.concat(picked, "; ") .. ".", "Từ dữ liệu quét, không cần mạng.", retry)
        end
    end

    -- Có sẵn trong bộ nhớ: không cần mạng
    local cache = self:cache()
    local key = self:cacheKey(name)
    if not force then
        local hit = cache:readSetting(key)
        if type(hit) == "table" and hit.answer then
            return self:showResult(name, hit.answer,
                "Đã lưu lúc đọc đến trang " .. tostring(hit.page or "?") .. ". Bấm 'Tra lại' để cập nhật theo tiến độ hiện tại.",
                function() self:lookup(raw_name, true) end)
        end
    end

    local cfg = self:loadConfig()
    local p, perr = self:resolveProvider(cfg)
    if not p then
        return self:showError(perr or ("Chưa tìm thấy API key.\nHãy nhập key trong plugin X-Ray, hoặc tạo file settings/nhanvat.json (xem Tools > Nhân vật > Trạng thái)."))
    end

    local run = function()
        local waiting = InfoMessage:new{ text = "Đang tra: " .. name .. " …" }
        UIManager:show(waiting)
        UIManager:forceRePaint()
        UIManager:scheduleIn(0.2, function()
            local function done_close() UIManager:close(waiting) end

            local lookback = self:getSetting("lookback", 80)
            local text = self:getContextText(lookback)
            local snippets, matched, nhits = build_snippets(text, name)
            if #snippets == 0 then
                -- không tìm thấy trong phần đã đọc: dùng cuối đoạn hiện tại
                snippets = { (text:sub(-1500):gsub("%s+", " ")) }
            end

            local title, author = self:getBookInfo()
            local cur = (self.ui.getCurrentPage and self.ui:getCurrentPage()) or 1
            local total = (self.ui.document and self.ui.document.getPageCount and self.ui.document:getPageCount()) or cur
            local pct = math.floor(cur / math.max(1, total) * 100)

            local system_text = "Bạn là trợ lý giúp người đọc nhớ lại nhân vật trong sách. Chỉ trả lời bằng tiếng Việt, ngắn gọn, văn bản thuần (không markdown, không dấu *)."
            local lines = {}
            lines[#lines + 1] = string.format('Cuốn sách: "%s"%s. Người đọc đang ở khoảng %d%% cuốn sách.',
                title or "?", author and (" của " .. tostring(author)) or "", pct)
            lines[#lines + 1] = string.format('Họ vừa chọn tên: "%s".', name)
            lines[#lines + 1] = "Dựa vào các đoạn trích bên dưới (đều nằm TRƯỚC vị trí đang đọc) để cho biết người này là ai. Tuyệt đối không tiết lộ nội dung phía sau vị trí đang đọc."
            lines[#lines + 1] = "Nếu đó là nhân vật có thật nổi tiếng, được phép bổ sung 1 câu kiến thức chung và ghi rõ (kiến thức chung). Nếu không phải tên người, hãy nói rõ. Nếu có nhiều người trùng tên, nêu từng người. Nếu đoạn trích chưa đủ, nói 'Chưa đủ thông tin trong phần đã đọc', không được bịa."
            lines[#lines + 1] = "Trả lời tối đa 4 dòng ngắn theo mẫu:\nLà ai: ...\nLàm gì: ...\nQuan hệ: ... (bỏ dòng này nếu không có thông tin)"
            lines[#lines + 1] = "\nCác đoạn trích:"
            for i, s in ipairs(snippets) do lines[#lines + 1] = string.format("[%d] ...%s...", i, s) end
            local user_text = table.concat(lines, "\n")

            local url, headers, body = build_request(p, system_text, user_text)
            local code, resp = http_post(url, headers, body)
            done_close()
            if not code then return self:showError(resp) end
            if code ~= 200 then
                local _, emsg = parse_response(p, resp)
                local hint = ""
                if code == 401 or code == 403 then hint = "\n(API key sai hoặc không có quyền)"
                elseif code == 429 then hint = "\n(Hết hạn mức hoặc gọi quá nhanh)"
                elseif code == 503 then hint = "\n(Máy chủ AI đang quá tải, thử lại sau ít phút)"
                elseif code == 404 then hint = "\n(Sai tên model: " .. p.model .. ")" end
                logger.warn("NhanVat: HTTP " .. tostring(code) .. " " .. tostring(resp):sub(1, 300))
                return self:showError("Lỗi " .. tostring(code) .. " từ " .. p.provider .. hint
                    .. (emsg and ("\n" .. tostring(emsg):sub(1, 200)) or ""))
            end
            local answer, aerr = parse_response(p, resp)
            if not answer then return self:showError(aerr) end
            answer = answer:gsub("%*%*", ""):gsub("^%s+", ""):gsub("%s+$", "")

            cache:saveSetting(key, { answer = answer, page = cur })
            pcall(function() cache:flush() end)
            local sub = string.format("%s · %d đoạn trích%s", p.model, #snippets,
                nhits > 0 and string.format(", thấy %d lần trong phần đã đọc", nhits) or ", không thấy tên trong phần đã đọc")
            self:showResult(name, answer, sub, function() self:lookup(raw_name, true) end)
        end)
    end

    if NetworkMgr:isOnline() then run() else NetworkMgr:runWhenOnline(run) end
end

-- ---------------------------------------------------------------- cài đặt nhỏ

function NhanVat:getSetting(k, default)
    local v = self:settingsFile():readSetting(k)
    if v == nil then return default end
    return v
end

function NhanVat:settingsFile()
    if not self._settings then
        self._settings = LuaSettings:open(DataStorage:getSettingsDir() .. "/nhanvat_settings.lua")
    end
    return self._settings
end

function NhanVat:statusText()
    local cfg = self:loadConfig()
    local p, perr = self:resolveProvider(cfg)
    local lines = {}
    if p then
        lines[#lines + 1] = "Provider: " .. p.provider
        lines[#lines + 1] = "Model: " .. tostring(p.model)
        lines[#lines + 1] = "API key: có (…" .. p.key:sub(-4) .. ")"
    else
        lines[#lines + 1] = perr or "Chưa tìm thấy API key"
    end
    lines[#lines + 1] = "Dữ liệu trong sách: " .. (self:embedded() and (#self:embedded() .. " phần (nhúng sẵn, không cần wifi)") or "không có")
    lines[#lines + 1] = "Nguồn cấu hình: " .. (#cfg._sources > 0 and table.concat(cfg._sources, ", ") or "không có")
    lines[#lines + 1] = "Đọc ngược: " .. tostring(self:getSetting("lookback", 80)) .. " trang"
    lines[#lines + 1] = "\nĐặt riêng (tùy chọn): tạo file koreader/settings/nhanvat.json, ví dụ\n{\"provider\":\"gemini\",\"gemini_api_key\":\"...\",\"model\":\"gemini-3.5-flash-lite\"}"
    return table.concat(lines, "\n")
end

function NhanVat:askName()
    local dialog
    dialog = InputDialog:new{
        title = "Tên nhân vật",
        input = "",
        buttons = { {
            { text = "Hủy", callback = function() UIManager:close(dialog) end },
            { text = "Tra", is_enter_default = true, callback = function()
                local name = dialog:getInputText()
                UIManager:close(dialog)
                self:lookup(name)
            end },
        } },
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function NhanVat:addToMainMenu(menu_items)
    menu_items.nhanvat = {
        text = _("Nhân vật (AI)"),
        sorting_hint = "tools",
        sub_item_table = {
            {
                text_func = function() return self:scanLabel() end,
                keep_menu_open = true,
                callback = function(touchmenu_instance)
                    if self._scan then self:scanPause() else self:scanStart() end
                    if touchmenu_instance then touchmenu_instance:updateItems() end
                end,
            },
            { text = _("Đặt API key mới (quét QR)"), callback = function() self:setupStart() end },
            { text = _("Tra tên nhân vật…"), callback = function() self:askName() end },
            {
                text_func = function() return "Đọc ngược: " .. tostring(self:getSetting("lookback", 80)) .. " trang" end,
                keep_menu_open = true,
                callback = function(touchmenu_instance)
                    local cur = self:getSetting("lookback", 80)
                    local nxt = LOOKBACK_CHOICES[1]
                    for i, v in ipairs(LOOKBACK_CHOICES) do
                        if v == cur then nxt = LOOKBACK_CHOICES[(i % #LOOKBACK_CHOICES) + 1]; break end
                    end
                    self:settingsFile():saveSetting("lookback", nxt)
                    pcall(function() self:settingsFile():flush() end)
                    if touchmenu_instance then touchmenu_instance:updateItems() end
                end,
            },
            { text = _("Trạng thái / API key"), keep_menu_open = true, callback = function()
                UIManager:show(InfoMessage:new{ text = self:statusText() })
            end },
            { text = _("Xóa dữ liệu quét + bộ nhớ đệm"), keep_menu_open = true, callback = function()
                self:scanPause()
                local c, st = self:cache(), self:store()
                c:reset({}); st:reset({})
                pcall(function() c:flush(); st:flush() end)
                UIManager:show(InfoMessage:new{ text = "Đã xóa.", timeout = 2 })
            end },
        },
    }
end

-- ---------------------------------------------------------------- gắn vào KOReader

function NhanVat:init()
    if self.ui.menu then self.ui.menu:registerToMainMenu(self) end

    if self.ui.highlight and self.ui.highlight.addToHighlightDialog then
        self.ui.highlight:addToHighlightDialog("nhanvat_lookup", function(this)
            return {
                text = "Nhân vật",
                callback = function()
                    local sel = this.selected_text or {}
                    local text = sel.text
                    pcall(function() this:onClose() end)
                    if text and text ~= "" then self:lookup(text) end
                end,
            }
        end)
    end

    if self.ui.dictionary and type(self.ui.dictionary.addToDictButtons) == "function" then
        self.ui.dictionary:addToDictButtons({
            id = "nhanvat_lookup",
            text = "Nhân vật",
            menu_text = "Nhân vật",
            callback = function(popup)
                local raw = popup and (popup.word or popup.text or popup.selection_text)
                if type(raw) == "table" then raw = raw.text or raw.word or raw.selection_text end
                if popup then pcall(function() UIManager:close(popup) end) end
                if type(raw) == "string" and raw ~= "" then self:lookup(raw) end
            end,
        })
    end
end

return NhanVat
