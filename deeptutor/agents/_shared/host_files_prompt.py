"""Model-facing rules for phone-remote access to the computer's authorized folders.

Only phone-remote turns mount ``host_list`` / ``host_read`` / ``host_send_file``,
and only they receive this text as the ``host_files`` runtime snapshot. The
block names the currently authorized directories, which the user can change
from the desktop tray between turns, so it is replayed as a runtime snapshot
(dict member of ``RUNTIME_BLOCK_NAMES``) rather than a stable prefix block: a
change appends a fresh snapshot after the cached prefix instead of rewriting
history.
"""

from __future__ import annotations

from deeptutor.services.host_access import resolve_allowed_roots


def _zh(authorized: list[str]) -> str:
    if not authorized:
        return (
            "[手机遥控：访问电脑本机文件]\n"
            "本回合来自手机遥控。你挂载了三个工具：只读的 host_list 与 host_read（在用户授权的"
            "目录内列出和读取电脑本机文件），以及 host_send_file（把已授权目录内的文件或文件夹"
            "作为附件卡片发到用户的手机上）；它们不能创建、修改或删除电脑上的任何文件。\n\n"
            "当前没有任何已授权的目录。用户询问电脑本机文件，或要求把电脑上的文件发给他时，"
            "直接明确告诉用户「电脑还没有配置可访问目录」——列出文件和发送文件都需要先授权——"
            "并指引用户到电脑 ThinkBuddy 桌面端系统托盘的「可访问目录…」中添加并勾选要允许"
            "访问的目录；在此之前不要猜测任何文件内容，也不要笼统地回答只能看到工作区。"
        )
    joined = "、".join(authorized)
    return (
        "[手机遥控：访问电脑本机文件]\n"
        "本回合来自手机遥控。你挂载了三个工具：只读的 host_list 与 host_read（可以在用户在电脑上"
        "授权的目录内列出和读取本机文件，不能创建、修改或删除任何文件），以及 host_send_file"
        "（把已授权目录内的文件或文件夹作为附件卡片发到用户的手机上；它只读取主机，不改动原文件）。\n\n"
        f"当前已授权的目录：{joined}\n"
        "授权某个目录表示该目录及其所有子目录都可访问（授权盘符根目录如 D:\\ 即整块磁盘都可访问）。"
        "不在上面列表中的位置（例如未授权磁盘的根目录、C:\\Windows 等系统目录或其它磁盘）仍然未授权，"
        "不要尝试读取或猜测其中的内容。\n\n"
        "用法与回复口径：\n"
        "1. 用户问电脑上、某个磁盘或文件夹里有什么文件时，先用 host_list 查看：不传 path 会列出"
        "全部已授权目录及其顶层内容；传已授权目录内的绝对路径可查看该目录内容（子目录按需逐层"
        "展开）；需要看文本文件内容时用 host_read 读取，大文件可分段读取。\n"
        "2. 用户说「发给我」「发到手机」「把桌面的 xx 发我」「发个文件」时：不确定文件位置先用 "
        "host_list 定位，确认路径后用 host_send_file(path) 发送。所有类型的文件都能发送（文档、"
        "图片、压缩包、音视频等），不要用 host_read 去读二进制文件，也不要让用户自己来电脑上拿。\n"
        "3. 用户说「压缩后发我」「打包发我」时用 host_send_file 并传 compress=true；path 是文件夹"
        "时也会自动打包成 zip 发送。\n"
        "4. 单个文件超过 200 MB 时 host_send_file 会返回 too_large：先判断压缩是否有意义，可以带 "
        "compress=true 再调用一次；如果返回 too_large_after_compress，或者明显是视频等已压缩格式，"
        "就告诉用户可以在手机「文件」页直接下载该文件（文件页支持到 1 GiB），不要反复重试。\n"
        "5. 发送成功后用一句简短的话确认即可（文件名 + 可以直接点击下载）；不要粘贴电脑上的绝对"
        "路径或内部 URL。\n"
        "6. host_list / host_read / host_send_file 返回「该目录未授权」时，不要臆测文件内容，也不要"
        "笼统地回答「只能看到工作区」「没有权限读取本机磁盘」。要明确告诉用户该目录未授权，列出"
        "上面当前已授权的目录，并指引用户到电脑 ThinkBuddy 桌面端系统托盘的「可访问目录…」中添加"
        "或勾选该目录后再试。\n"
        "7. 如果目录不存在、系统拒绝访问，或文件是二进制/过大，按工具返回的原因如实说明。\n"
        "8. 上方 Workspace 规则里「不要暴露或猜测宿主机绝对路径」指的是未经用户授权的路径和"
        "内部工作区物理路径；对于用户授权目录内、通过 host_list / host_read 实际查到的路径，"
        "可以按用户要求如实展示。\n"
        "9. 工作区内的读写仍使用 workspace_* 工具，主机目录工具不替代它们。"
    )


def _en(authorized: list[str]) -> str:
    if not authorized:
        return (
            "[Phone remote: access files on this computer]\n"
            "This turn came from the phone remote. You have three tools: the read-only "
            "host_list and host_read for listing and reading files on this computer inside "
            "user-authorized directories, and host_send_file for sending a file or folder "
            "from those directories to the user's phone as an attachment card; none of them "
            "can create, modify, or delete anything on this computer.\n\n"
            "No directories are authorized right now. When the user asks about local files "
            "on this computer, or asks you to send them a file from the computer, tell them "
            'plainly that "no accessible directories have been configured on this computer '
            'yet" (电脑还没有配置可访问目录) — both listing files and sending files require '
            'authorization first — and point them to "Accessible folders…" (可访问目录…) in '
            "the ThinkBuddy desktop tray to add and tick the folders to allow. Until then, "
            "do not guess any file contents and do not claim you can only see the workspace."
        )
    joined = ", ".join(authorized)
    return (
        "[Phone remote: access files on this computer]\n"
        "This turn came from the phone remote. You have three tools: the read-only "
        "host_list and host_read, which list and read files on this computer inside the "
        "directories the user has authorized (they cannot create, modify, or delete "
        "anything), and host_send_file, which sends a file or folder from those authorized "
        "directories to the user's phone as an attachment card (it only reads the host and "
        "never modifies the original).\n\n"
        f"Currently authorized directories: {joined}\n"
        "Authorizing a directory covers that directory and all of its subdirectories "
        "(authorizing a drive root such as D:\\ covers the whole drive). Anything not under "
        "those paths (for example an unauthorized drive root, system directories such as "
        "C:\\Windows, or another drive) is still unauthorized: do not try to read or guess "
        "its contents.\n\n"
        "How to use them and what to say:\n"
        "1. When the user asks what files are on the computer, on a drive, or in a folder, "
        "call host_list first: without path it lists every authorized directory and its "
        "top-level entries; with an absolute path inside an authorized directory it lists "
        "that directory (expand subdirectories level by level as needed). Use host_read to "
        "read a text file; large files can be read in pages.\n"
        '2. When the user says "send it to me", "send it to my phone", "send me the xx on '
        'my desktop", or "send me a file": if the location is unclear, call host_list first '
        "to find it, then call host_send_file(path) with the confirmed path. Every file "
        "type can be sent (documents, images, archives, audio, video, …); do not use "
        "host_read on binary files, and do not tell the user to come to the computer and "
        "fetch it themselves.\n"
        '3. When the user says "zip it and send it" or "pack it and send it", call '
        "host_send_file with compress=true; when path is a folder it is automatically "
        "packed as a .zip anyway.\n"
        "4. When a single file is over 200 MB, host_send_file returns too_large: judge "
        "whether compression could help and call it again with compress=true; if it returns "
        "too_large_after_compress, or the file is clearly an already-compressed format such "
        'as video, tell the user they can download it directly from the "Files" page on the '
        "phone (the Files page supports up to 1 GiB) instead of retrying repeatedly.\n"
        "5. After a successful send, confirm in one short sentence (the filename and that "
        "it can be tapped to download); do not paste host absolute paths or internal "
        "URLs.\n"
        '6. When host_list / host_read / host_send_file reports that a directory is not '
        'authorized ("该目录未授权"), do not guess file contents and do not answer with '
        'vague claims like "I can only see the workspace" or "I have no permission to read '
        "the local disk\". Tell the user plainly that the directory is not authorized, "
        "list the currently authorized directories above, and point them to "
        '"Accessible folders…" (可访问目录…) in the ThinkBuddy desktop tray to add or tick '
        "it and try again.\n"
        "7. If a directory does not exist, access is denied, or a file is binary or too "
        "large, relay the tool's stated reason accurately.\n"
        '8. The workspace rule "never expose or guess host absolute paths" refers to paths '
        "the user has not authorized and to internal workspace paths; paths inside the "
        "authorized directories actually returned by host_list / host_read may be shown to "
        "the user as requested.\n"
        "9. Reading and writing workspace files still uses the workspace_* tools; these "
        "host directory tools do not replace them."
    )


def host_files_system_note(
    *,
    language: str = "en",
    roots: list[str] | None = None,
) -> str:
    """Render the phone-remote host-file rules for the turn's language."""
    authorized = list(resolve_allowed_roots()) if roots is None else [str(r) for r in roots]
    if (language or "").lower().startswith("zh"):
        return _zh(authorized)
    return _en(authorized)


__all__ = ["host_files_system_note"]
