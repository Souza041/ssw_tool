#ifndef MyAppVersion
  #define MyAppVersion "0.2.25"
#endif
#ifndef SourceRoot
  #define SourceRoot "."
#endif
#ifndef OutputLabel
  #define OutputLabel MyAppVersion
#endif

[Setup]
AppId={{C80DEBF4-04D8-4D5D-961B-C6007B7F2CB2}
AppName=Nexus Local Agent
AppVersion={#MyAppVersion}
AppPublisher=Rodobras
DefaultDirName={localappdata}\Programs\Nexus Local Agent
DefaultGroupName=Nexus Local Agent
OutputDir={#SourceRoot}\dist\installer\{#OutputLabel}
OutputBaseFilename=NexusAgentSetup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\NexusAgent.exe
CloseApplications=yes
RestartApplications=no

; Remove bibliotecas da versão anterior. Perfis, configuração, DPAPI e checkpoints ficam em
; {localappdata}\Nexus\Agent e nunca são tocados pelo instalador.
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#SourceRoot}\dist\NexusAgent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Nexus Local Agent"; Filename: "{app}\NexusAgent.exe"
Name: "{userstartup}\Nexus Local Agent"; Filename: "{app}\NexusAgent.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\Nexus Local Agent"; Filename: "{app}\NexusAgent.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na área de trabalho"; Flags: unchecked

[Run]
Filename: "{app}\NexusAgent.exe"; Description: "Iniciar Nexus Local Agent"; Flags: nowait postinstall skipifsilent

[Code]
{ Versões onedir (0.2.22+) encerram a pedido e avisam quando há tarefa em andamento. }
function WaitNamedPipe(Name: String; Timeout: DWORD): BOOL;
  external 'WaitNamedPipeW@kernel32.dll stdcall';

function InstalledAcceptsShutdown(): Boolean;
var
  Text: String;
  Installed, First: Int64;
begin
  { A pasta _internal não serve de critério: ela permanece após um rollback para a 0.2.21. }
  Result := RegQueryStringValue(HKA, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{C80DEBF4-04D8-4D5D-961B-C6007B7F2CB2}_is1', 'DisplayVersion', Text)
    and StrToVersion(Text, Installed) and StrToVersion('0.2.22', First)
    and (ComparePackedVersion(Installed, First) >= 0);
end;

{ Até a 0.2.21 (onefile), o bootloader pode ficar preso depois que o agente já terminou.
  Sem o canal local do agente não há tarefa a perder: encerra só o executável deste diretório. }
function StopLegacyAgent(): String;
var
  Locator, Service, Items, Item: Variant;
  Index: Integer;
begin
  Result := '';
  if WaitNamedPipe('\\.\pipe\NexusLocalAgentDesktop', 1) then
  begin
    Result := 'O Nexus Local Agent está aberto. Conclua as tarefas, use "Sair" no ícone da bandeja e tente novamente.';
    exit;
  end;
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('.', 'root\CIMV2');
    Items := Service.ExecQuery('SELECT * FROM Win32_Process WHERE Name=''NexusAgent.exe''');
    for Index := 0 to Items.Count - 1 do
    begin
      Item := Items.ItemIndex(Index);
      if not VarIsNull(Item.ExecutablePath) then
        if CompareText(Item.ExecutablePath, ExpandConstant('{app}\NexusAgent.exe')) = 0 then
        begin
          Log('Encerrando bootloader residual da versão anterior.');
          Item.Terminate();
        end;
    end;
    Sleep(500);
  except
    Log('Verificação do bootloader residual indisponível: ' + GetExceptionMessage);
  end;
end;

function StopAgent(): String;
var
  Code: Integer;
begin
  Result := '';
  if not FileExists(ExpandConstant('{app}\NexusAgent.exe')) then
    exit;
  if not InstalledAcceptsShutdown() then
  begin
    Result := StopLegacyAgent();
    exit;
  end;
  if not Exec(ExpandConstant('{app}\NexusAgent.exe'), '--shutdown', '', SW_HIDE, ewWaitUntilTerminated, Code) then
    Code := 3;
  if Code = 2 then
    Result := 'O Nexus Local Agent está executando uma tarefa. Aguarde a conclusão e tente novamente.'
  else if Code <> 0 then
    Result := 'O Nexus Local Agent não encerrou. Use "Sair" no ícone da bandeja e tente novamente.';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := StopAgent();
end;

function InitializeUninstall(): Boolean;
var
  Problem: String;
begin
  Problem := StopAgent();
  Result := Problem = '';
  if not Result then
    SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
end;
