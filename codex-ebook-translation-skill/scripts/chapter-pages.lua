local function is_anchor_block(block)
  if block.t ~= "Para" and block.t ~= "Plain" then return false end
  for _, inline in ipairs(block.content) do
    if inline.t ~= "Space" and (inline.t ~= "Span" or inline.identifier == "" or #inline.content ~= 0) then
      return false
    end
  end
  return #block.content > 0
end

function Pandoc(doc)
  local epub = FORMAT:match("^epub")
  if not epub and FORMAT ~= "latex" then return doc end
  local depth = tonumber(pandoc.utils.stringify(doc.meta["chapter-page-depth"] or "1"))
  if not depth or depth < 1 or depth > 6 then error("Invalid chapter-page-depth") end
  doc.meta["chapter-page-depth"] = nil
  local blocks, anchors = pandoc.List(), pandoc.List()
  local preceding_heading
  for _, block in ipairs(doc.blocks) do
    if is_anchor_block(block) then
      anchors:insert(block)
    else
      if block.t == "Header" then
        if not epub and block.level <= depth and (not preceding_heading or block.level <= preceding_heading) then
          blocks:insert(pandoc.RawBlock("latex", "\\clearpage"))
        end
        preceding_heading = block.level
      else
        preceding_heading = nil
      end
      if block.t == "Para" and block.content[1] and block.content[1].t == "Image" then
        if epub then
          block = pandoc.Div({block}, pandoc.Attr("", {"illustration"}))
        else
          block.content:insert(1, pandoc.RawInline("latex", "\\noindent "))
        end
      end
      if epub and block.t == "Header" and block.level <= depth then
        blocks:insert(block)
        for _, anchor in ipairs(anchors) do
          blocks:insert(pandoc.Plain(anchor.content))
        end
      else
        blocks:extend(anchors)
        blocks:insert(block)
      end
      anchors = pandoc.List()
    end
  end
  blocks:extend(anchors)
  doc.blocks = blocks
  return doc
end
