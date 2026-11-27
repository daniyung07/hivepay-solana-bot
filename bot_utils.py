"""
bot_utils.py
JavaScript DOM scrapers for atomic WhatsApp Web message extraction.
Ported directly from AutoBot #1.
"""

SCRAPER_SCRIPT = r"""
    var bubble = arguments[0];
    var result = {quote: "", reply: "", sender_in_bubble: "", time: "", has_image: false};

    var rmBtn = bubble.querySelector('div.read-more-button, [role="button"][aria-label*="Read more"]');
    if (rmBtn) {
        try { rmBtn.click(); } catch(e) {}
    }

    var copyable = bubble.querySelector('.copyable-text');
    if (copyable) {
        var metadata = copyable.getAttribute('data-pre-plain-text');
        if (metadata) {
            var parts = metadata.split(']');
            if (parts.length > 1) { result.time = parts[0].replace('[', '').trim(); }
        }
    }

    var quoteNode = bubble.querySelector('[aria-label*="uoted"]'); 
    if (quoteNode) { result.quote = quoteNode.innerText.replace(/[\r\n]+/g, "|"); }

    var clone = bubble.cloneNode(true);
    var quoteInClone = clone.querySelector('[aria-label*="uoted"]');
    if (quoteInClone) { quoteInClone.remove(); }

    var metas = clone.querySelectorAll('div[data-testid="msg-meta"], div[data-testid="reaction-bubble"], span[data-testid="tail-in"], span[data-testid="tail-out"]');
    metas.forEach(function(e) { e.remove(); });

    var potentialName = clone.querySelector('span[style*="color"]');
    if (potentialName) {
         result.sender_in_bubble = potentialName.innerText;
         potentialName.remove();
    } else {
        var possibleHeaders = clone.querySelectorAll('span[dir="auto"]');
        for (var i = 0; i < possibleHeaders.length; i++) {
            var txt = possibleHeaders[i].innerText;
            if (txt.length < 30 && !/\d{1,2}:\d{2}/.test(txt) && !/^[0-9+\-*\/().\s]+$/.test(txt)) { 
                result.sender_in_bubble = txt;
                possibleHeaders[i].remove(); 
                break; 
            }
        }
    }

    // Audio/Voice Note
    var audio = clone.querySelector('[data-icon*="audio"], [data-testid*="audio"], [data-icon*="ptt"], [data-testid*="ptt"]');
    if (audio) { result.reply = "[Voice Note]"; return result; }

    // Sticker
    var sticker = clone.querySelector('img[src*="sticker"], img[alt*="Sticker"], span[data-icon="sticker"], [data-testid*="sticker"]');
    if (sticker) { result.reply = "[Sticker]"; return result; }

    // Image
    var image = clone.querySelector('img[src^="blob:"], img[src*="blob"], div[data-testid="media-canvas"]');
    if (image && !sticker) {
        result.has_image = true;
        result.reply = "[Image Attached]"; 
        return result;
    }

    function getDeepText(node) {
        if (!node) return "";
        if (node.nodeType === Node.TEXT_NODE) return node.textContent;
        if (node.nodeName === "IMG") { 
            var alt = node.getAttribute("alt");
            return alt ? alt : ""; 
        } 
        var text = "";
        for (var child of node.childNodes) { text += getDeepText(child) + " "; }
        return text;
    }

    var copyableClone = clone.querySelector('div.copyable-text');
    var finalText = "";

    if (copyableClone) {
        var selectable = copyableClone.querySelector('span.selectable-text');
        if (selectable) { finalText = getDeepText(selectable); } 
        else { finalText = getDeepText(copyableClone); }
    } else { finalText = getDeepText(clone); }

    finalText = finalText.replace(/\s+/g, ' ').trim();
    if (result.sender_in_bubble && finalText.startsWith(result.sender_in_bubble)) {
        finalText = finalText.replace(result.sender_in_bubble, "").trim();
    }

    if (finalText === "" && result.sender_in_bubble && result.reply !== "[Sticker]") {
        finalText = result.sender_in_bubble;
        result.sender_in_bubble = "Unknown"; 
    }

    result.reply = finalText;
    return result;
"""

BATCH_SCRAPER_SCRIPT = r"""
    var bubbles = arguments[0];
    var results = [];

    function getDeepText(node) {
        if (!node) return "";
        if (node.nodeType === Node.TEXT_NODE) return node.textContent;
        if (node.nodeName === "IMG") return node.getAttribute("alt") || "";
        var text = "";
        for (var child of node.childNodes) { text += getDeepText(child) + " "; }
        return text;
    }

    for (var b = 0; b < bubbles.length; b++) {
        var bubble = bubbles[b];
        var item = {
            id: "",
            is_outgoing: false,
            time: "",
            quote: "",
            reply: "",
            sender: "Unknown",
            has_image: false
        };

        if (!bubble) {
            results.push(item);
            continue;
        }

        item.id = bubble.getAttribute("data-testid") || bubble.getAttribute("data-id") || "";
        if (bubble.querySelector('span[data-testid="tail-out"]') ||
            bubble.classList.contains('message-out') ||
            (bubble.closest && bubble.closest('div.message-out')) ||
            bubble.querySelector('span[data-testid="msg-check"], span[data-testid="msg-dblcheck"], span[data-testid="msg-dblcheck-ack"], [data-icon="msg-check"], [data-icon="msg-dblcheck"], [data-icon="msg-dblcheck-ack"]')) {
            item.is_outgoing = true;
        }

        var rmBtn = bubble.querySelector('div.read-more-button, [role="button"][aria-label*="Read more"]');
        if (rmBtn) {
            try { rmBtn.click(); } catch(e) {}
        }

        var copyable = bubble.querySelector('.copyable-text');
        var metadata = copyable ? copyable.getAttribute('data-pre-plain-text') : bubble.getAttribute('data-pre-plain-text');
        if (metadata) {
            var parts = metadata.split('] ');
            if (parts.length > 1) {
                item.sender = parts[1].split(':', 1)[0].trim();
                item.time = parts[0].replace('[', '').trim();
            } else {
                var pBracket = metadata.split(']');
                if (pBracket.length > 1) item.time = pBracket[0].replace('[', '').trim();
            }
        }

        if (item.sender.indexOf('~') !== -1) {
            var sParts = item.sender.split('~');
            item.sender = sParts[sParts.length - 1].trim();
        }

        if (item.sender.toLowerCase() === "you" || item.sender.toLowerCase() === "me") {
            item.is_outgoing = true;
        }

        if (item.sender === "Unknown" || item.sender.startsWith("+") || /^[0-9+\-()\s]+$/.test(item.sender)) {
            var spans = bubble.querySelectorAll("span");
            for (var s = 0; s < spans.length; s++) {
                var stxt = spans[s].innerText || "";
                if (stxt.startsWith("~")) {
                    var pn = stxt.replace("~", "").trim();
                    if (pn) { item.sender = pn; break; }
                }
            }
        }

        var quoteNode = bubble.querySelector('[aria-label*="uoted"]');
        if (quoteNode) {
            item.quote = quoteNode.innerText.replace(/[\r\n]+/g, "|");
        }

        var clone = bubble.cloneNode(true);
        var quoteInClone = clone.querySelector('[aria-label*="uoted"]');
        if (quoteInClone) quoteInClone.remove();

        var metas = clone.querySelectorAll('div[data-testid="msg-meta"], div[data-testid="reaction-bubble"], span[data-testid="tail-in"], span[data-testid="tail-out"]');
        metas.forEach(function(e) { e.remove(); });

        var potentialName = clone.querySelector('span[style*="color"]');
        var sender_in_bubble = "";
        if (potentialName) {
            sender_in_bubble = potentialName.innerText.trim();
            potentialName.remove();
        }

        if (item.sender === "Unknown" && sender_in_bubble && !/^\d{1,2}:\d{2}/.test(sender_in_bubble)) {
            item.sender = sender_in_bubble;
        }

        // Image detection
        var imgEl = clone.querySelector('img[src^="blob:"], img[src*="blob"], div[data-testid="media-canvas"]');
        var sticker = clone.querySelector('img[src*="sticker"], img[alt*="Sticker"], span[data-icon="sticker"], [data-testid*="sticker"]');
        if (imgEl && !sticker) {
            item.has_image = true;
            item.reply = "[Image Attached]";
        }

        if (!item.reply) {
            var copyableClone = clone.querySelector('div.copyable-text');
            var finalText = "";
            if (copyableClone) {
                var selectable = copyableClone.querySelector('span.selectable-text');
                finalText = selectable ? getDeepText(selectable) : getDeepText(copyableClone);
            } else {
                finalText = getDeepText(clone);
            }
            finalText = finalText.replace(/\s+/g, ' ').trim();
            if (sender_in_bubble && finalText.startsWith(sender_in_bubble)) {
                finalText = finalText.replace(sender_in_bubble, "").trim();
            }
            item.reply = finalText;
        }

        results.push(item);
    }

    return results;
"""
