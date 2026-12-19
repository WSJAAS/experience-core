; SPDX-License-Identifier: GPL-3.0-only
Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID lzma
!include "MUI2.nsh"
!include "x64.nsh"

!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\ExperienceCore"
!define MENU "$SMPROGRAMS\Experience Core"
Name "Experience Core"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\Experience Core"
VIProductVersion "0.1.0.0"
VIAddVersionKey "ProductName" "Experience Core"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "Experience Core Windows x64 离线安装包"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Copyright (c) 2026 WSJAAS"

!define MUI_WELCOMEPAGE_TEXT "安装日程与备忘助手、共享知识命令行和 MCP 中继。$\r$\n$\r$\n已包含运行环境，无需联网或管理员权限。安装仅对当前用户有效，不更改 PATH，不启用开机自启。$\r$\n$\r$\n安装完成后，从开始菜单打开「Experience Core → 日程与备忘」。"
!insertmacro MUI_PAGE_WELCOME
!define MUI_LICENSEPAGE_TEXT_TOP "Experience Core 自有代码采用 GPL-3.0-only（仅第 3 版）。第三方组件保留原许可。"
!define MUI_LICENSEPAGE_TEXT_BOTTOM "安装目录随附对应源码与许可。"
!define MUI_LICENSEPAGE_BUTTON "下一步(&N) >"
!insertmacro MUI_PAGE_LICENSE "${PAYLOAD}\LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TEXT "从开始菜单的 Experience Core 文件夹打开「日程与备忘」，或查看「使用说明」了解命令行和 MCP。$\r$\n$\r$\n日程数据保存在当前用户的本地应用数据目录中，卸载时保留。"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
    ${IfNot} ${IsNativeAMD64}
        MessageBox MB_OK|MB_ICONSTOP "此安装包需要 Windows x64。" /SD IDOK
        Abort
    ${EndIf}
    SetRegView 64
    ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
    ${If} $0 != ""
    ${OrIf} ${FileExists} "${MENU}\日程与备忘.lnk"
    ${OrIf} ${FileExists} "${MENU}\使用说明.lnk"
        MessageBox MB_OK|MB_ICONSTOP "发现已有安装或同名快捷方式。请先退出并卸载旧版。卸载保留日程数据。" /SD IDOK
        Abort
    ${EndIf}
FunctionEnd

Section
    ; 静默安装同样检查目录，不能覆盖已有文件，也不接管其他程序目录。
    FindFirst $0 $1 "$INSTDIR\*"
    ${DoWhile} $1 != ""
        ${If} $1 != "."
        ${AndIf} $1 != ".."
            FindClose $0
            MessageBox MB_OK|MB_ICONSTOP "安装目录非空，请选择新的空目录。" /SD IDOK
            SetErrorLevel 2
            Abort
        ${EndIf}
        FindNext $0 $1
    ${Loop}
    FindClose $0
    ClearErrors
    SetOutPath "$INSTDIR"
    IfErrors install_failed
    File /r "${PAYLOAD}\*"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    IfErrors install_failed
    CreateDirectory "${MENU}"
    CreateShortcut "${MENU}\日程与备忘.lnk" "$INSTDIR\runtime\pythonw.exe" '-I -B -X utf8 -m experience_core.cli desktop --data-dir "$LOCALAPPDATA\ExperienceCore\data\scheduler"'
    CreateShortcut "${MENU}\使用说明.lnk" "$WINDIR\System32\notepad.exe" '"$INSTDIR\docs\WINDOWS_INSTALLER.md"'
    WriteRegStr HKCU "${KEY}" "DisplayName" "Experience Core (x64)"
    WriteRegStr HKCU "${KEY}" "Publisher" "WSJAAS"
    WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
    WriteRegStr HKCU "${KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    WriteRegStr HKCU "${KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
    WriteRegDWORD HKCU "${KEY}" "NoModify" 1
    WriteRegDWORD HKCU "${KEY}" "NoRepair" 1
    IfErrors install_failed
    Return
install_failed:
    SetErrorLevel 3
    Abort "安装未完成，请检查可用空间和目录权限。"
SectionEnd

Section "Uninstall"
    SetRegView 64
    ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
    ${If} $0 != "$INSTDIR"
        SetErrorLevel 2
        Abort "安装位置与登记不一致，已停止卸载。"
    ${EndIf}
    ClearErrors
    Delete "$INSTDIR\runtime\python312.dll"
    IfErrors uninstall_locked
    ; 逐文件卸载，只移除本版本安装的内容和已空的目录。
    !include "${REMOVE_FILES}"
    ClearErrors
    Delete "${MENU}\日程与备忘.lnk"
    Delete "${MENU}\使用说明.lnk"
    IfErrors uninstall_locked
    RMDir "${MENU}"
    DeleteRegKey HKCU "${KEY}"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
    Return
uninstall_locked:
    SetErrorLevel 3
    Abort "程序文件仍被占用或无法移除。请退出托盘后台，关闭命令行和 MCP 会话，解除文件占用后再试。"
SectionEnd
