import win32clipboard
from pathlib import Path

def copy_html_to_clipboard(html_content: str, text_content: str = ""):
    CF_HTML = win32clipboard.RegisterClipboardFormat("HTML Format")
    
    header = (
        "Version:0.9\r\n"
        "StartHTML:00000000\r\n"
        "EndHTML:00000000\r\n"
        "StartFragment:00000000\r\n"
        "EndFragment:00000000\r\n"
    )
    
    start_html = len(header)
    fragment_start_marker = "<!--StartFragment-->"
    fragment_end_marker = "<!--EndFragment-->"
    
    prefix = "<html><body>" + fragment_start_marker
    postfix = fragment_end_marker + "</body></html>"
    
    full_str = prefix + html_content + postfix
    
    # Calculate byte offsets
    header_template = (
        "Version:0.9\r\n"
        "StartHTML:{:08d}\r\n"
        "EndHTML:{:08d}\r\n"
        "StartFragment:{:08d}\r\n"
        "EndFragment:{:08d}\r\n"
    )
    
    dummy_header = header_template.format(0, 0, 0, 0)
    header_len = len(dummy_header.encode('utf-8'))
    
    start_html_idx = header_len
    start_fragment_idx = header_len + len(("<html><body>" + fragment_start_marker).encode('utf-8'))
    end_fragment_idx = start_fragment_idx + len(html_content.encode('utf-8'))
    end_html_idx = end_fragment_idx + len((fragment_end_marker + "</body></html>").encode('utf-8'))
    
    final_header = header_template.format(start_html_idx, end_html_idx, start_fragment_idx, end_fragment_idx)
    clipboard_data = (final_header + prefix + html_content + postfix).encode('utf-8')
    
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(CF_HTML, clipboard_data)
        if text_content:
            win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, text_content)
    finally:
        win32clipboard.CloseClipboard()
    print("Successfully copied rich-text HTML to Windows Clipboard!")

if __name__ == "__main__":
    html_file = Path(r"E:\Agent\WeChat\Nucleation\article.html")
    txt_file = Path(r"E:\Agent\WeChat\Nucleation\article.md")
    copy_html_to_clipboard(html_file.read_text(encoding="utf-8"), txt_file.read_text(encoding="utf-8"))
