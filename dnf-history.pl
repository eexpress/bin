#!/usr/bin/perl
# 列出 dnf 安装过的软件
#
# 一行 = 一次手动安装（一条 dnf install 命令装进来的那批包），
#   之后又被删掉的包不挪走，仍留在同一行末尾，标上删除线（非终端显示为「（已删）」）。
#   整条命令装的包已经全删了，那一行挪到「安装后又删除的软件」里。
#
# 默认只看“你亲自要的”包：dnf history 里 Reason=User 的那些。
#   当依赖被带进来的（Reason=Dependency / Weak Dependency / Group / Clean）一律不列。
#   默认还滤掉 *-devel / *-headers / *-static / *-libs / *-doc(s) / *-common /
#   *-filesystem 这类开发件和子包（给别的包用的零件，不算“软件”）。
#   -a 或 --all：连“命令行里点过名、但 dnf 记成 Dependency”的包也列出来
#                （比如它早先被 glib2-devel 当依赖装上，后来 dnf install 只是空跑）
#   -d 或 --dev：把上面滤掉的开发件/子包也列出来
#
#   1) 安装的软件：现在还在系统里的（源仓库 / rpm 文件·URL 分开）
#   2) 安装后又删除的软件：自己装过、后来又被 remove 的
#
# 做法：读 dnf history info 里每个事务真实的 Action / NEVRA / Reason / Repository，
#   再用 rpm -qa 核对当前实况。
#   → 升级覆盖的旧版本不会再冒出来；dnf remove 'ollama*' 这类通配也能对上；
#     只是出现在命令行、实际没装上的包不会出现。
#   装机镜像（--installroot / kiwi）里的事务整体排除。
use strict;
use warnings;

local $ENV{DNF5_FORCE_COLUMNS} = 400;
local $ENV{LC_ALL} = 'C';

my $ALL = (grep { /^-(?:-all|a)$/ } @ARGV) ? 1 : 0;
my $DEV = (grep { /^-(?:-dev|d)$/ } @ARGV) ? 1 : 0;

my %SUBPKG = map { $_ => 1 } qw(devel headers static libs doc docs common filesystem);
sub subpkg { my $n = lc shift; return scalar grep { $n =~ /-$_-?$/ } keys %SUBPKG }

sub unesc { my $s = shift; $s =~ s/\\x([0-9a-fA-F]{2})/chr hex $1/ge; return $s }

sub pkgname {
    my $n = shift;
    return $1 if $n =~ /^(.+?)-\d+:/;                     # dnf5 的 NEVRA 带 epoch
    $n =~ s/\.(?:noarch|x86_64|aarch64|i[3-6]86|src)$//;  # 老格式退回按连字符切
    my @f = split /-/, $n;
    return @f > 2 ? join('-', @f[ 0 .. $#f - 2 ]) : $n;
}

# ---------- 一次读完所有事务 ----------
my (@tx, %desc);
open my $fh, '-|', 'dnf', 'history', 'info', '1..99999' or die "dnf: $!\n";
my ($cur, $sect);
while (my $line = <$fh>) {
    chomp $line;
    if ($line =~ /^Transaction ID\s*:\s*(\d+)/) {
        $cur = { id => $1, desc => '', pkgs => [] };
        push @tx, $cur;
        $desc{$1} = '';
        undef $sect;
        next;
    }
    next unless $cur;
    if ($line =~ /^Description\s*:\s*(.*)$/) {
        $cur->{desc} = $desc{ $cur->{id} } = unesc($1);
        next;
    }
    if ($line =~ /^Packages altered:/)      { $sect = 'pkg'; next }
    if ($line =~ /^(?:Groups|Environment)\s+altered:/) { undef $sect; next }
    if ($line !~ /\S/)                      { undef $sect; next }
    if ($line =~ /^\S[^:]*\s*:\s/)          { next }   # 其余头部字段
    next unless $sect && $sect eq 'pkg';
    if ($line =~ /^\s+(Install|Upgrade|Reinstall|Downgrade|Remove|Replaced|Obsoleted|Obsoletes)
                  \s+(\S+)\s+(User|Group|Dependency|Weak\s+Dependency|Clean|Unknown)\s+(\S+)\s*$/x) {
        push @{ $cur->{pkgs} }, { act => $1, nevra => $2, reason => $3, repo => $4 };
    }
}
close $fh;
die "解析不出任何事务（本脚本按 dnf5 的 history 格式写）\n" unless @tx;

# ---------- 命令行里用户点名的包 ----------
my %wanted;   # name => 事务 id（命令行点名的那个事务）
my %ord;      # name => 在命令行里的位置，用来按原命令顺序排

sub spec_hits {                      # spec 命中包名？（规格名 / rpm 文件名 / 通配）
    my ($name, $spec) = @_;
    my $s = lc $spec;
    $s =~ s{^.*/}{};
    $s =~ s/\.rpm$//;
    $s =~ s/\.(?:noarch|x86_64|aarch64|i[3-6]86)$//;
    my $n = lc $name;
    return 1 if $s eq $n;
    return 1 if $s =~ /^\Q$n\E-\d/;                       # 规格写成 名字-版本-... （rpm 文件名）
    return 0 unless $s =~ /[*?]/;                          # 没有通配就只能精确命中
    my $pat = join '', map { $_ eq '*' ? '.*' : $_ eq '?' ? '.' : quotemeta $_ } split //, $s;
    return $n =~ /^$pat$/ ? 1 : 0;
}

my %installed;
open my $rf, '-|', 'rpm', '-qa', '--qf', '%{NAME}\n' or die "rpm: $!\n";
while (<$rf>) { chomp; $installed{$_} = 1 }
close $rf;

my %first;    # name => { reason, repo, desc, id, build }   第一次装进来
my %userid;   # name => 第一次被记成 Reason=User 的事务
my %reason;   # name => 最近一次装/升级记录的 Reason
my %last;     # name => { repo, desc, id }                   最近一次装/升级记录
my %removed;  # name => 最后一次被删的事务 id
my %replaced; # name => 被 Replaced / Obsoleted 顶掉（不算自己删的）

for my $t (sort { $a->{id} <=> $b->{id} } @tx) {
    my $build = $t->{desc} =~ /--installroot|\bkiwi/ ? 1 : 0;

    # 解析命令行：子命令 + 位置参数（跳过 -x 选项）
    my (@spec, $sub);
    if (!$build) {
        my @w = split /\s+/, $t->{desc};
        shift @w while @w && $w[0] =~ m{^(?:sudo|(?:.*/)?dnf[05]?)$};
        while (my $x = shift @w) {
            next if $x =~ /^-/;
            $sub = $x;
            last;
        }
        if (defined $sub && $sub =~ /^(?:install|install-n|reinstall|upgrade|update|up|swap|downgrade|distro-sync)$/) {
            @spec = grep { !/^-/ } @w;
        }
    }

    my %bye;
    for my $p (@{ $t->{pkgs} }) {
        my $nm = pkgname($p->{nevra});
        $bye{$nm} = 1 if $p->{act} eq 'Remove' || $p->{act} eq 'Replaced' || $p->{act} =~ /^Obsolet/;
        if ($p->{act} eq 'Remove') { $removed{$nm} = $t->{id}; next }
        if ($p->{act} eq 'Replaced' || $p->{act} =~ /^Obsolet/) { $replaced{$nm} = 1; next }
        $first{$nm} ||= { reason => $p->{reason}, repo => $p->{repo}, desc => $t->{desc},
                          id => $t->{id}, build => $build };
        $userid{$nm} ||= $t->{id} if ($p->{reason} || '') eq 'User';
        $reason{$nm} = $p->{reason};
        $last{$nm}   = { repo => $p->{repo}, desc => $t->{desc}, id => $t->{id} };
    }

    # 命令行点名的包（swap 里被换掉的那边不算“装过”）
    my $pos = 0;
    for my $s (@spec) {
        my $i = $pos++;
        my %names;
        for my $p (@{ $t->{pkgs} }) {
            my $nm = pkgname($p->{nevra});
            next if $bye{$nm};
            $names{$nm} = 1 if $p->{act} ne 'Remove' && spec_hits($nm, $s);
        }
        %names = map { $_ => 1 } grep { spec_hits($_, $s) } keys %installed unless %names;
        for my $nm (keys %names) {
            next if defined $wanted{$nm};
            $wanted{$nm} = $t->{id};
            $ord{$nm}    = $i;
        }
    }
}

# 一个包算不算“自己装过”：Reason=User；-a 时连命令行点过名的也算
sub mine {
    my $name = shift;
    return 1 if $ALL && $wanted{$name};               # -a：命令行点过名就算
    return 0 if ($first{$name} || {})->{build};
    return 1 if ($reason{$name} || '') eq 'User';
    return 0;
}

# ---------- 归组：一行一条安装命令 ----------
my %G;   # "kind\0gid" => { kind, gid, items => [ { name, desc, dead } ] }
sub push_grp {
    my ($kind, $gid, $name, $desc) = @_;
    push @{ $G{"$kind\0$gid"}{items} }, { name => $name, desc => $desc };
    $G{"$kind\0$gid"}{kind} = $kind;
    $G{"$kind\0$gid"}{gid}  = $gid;
}

for my $name (keys %installed) {
    next unless $last{$name};
    next unless mine($name);
    next if !$DEV && subpkg($name);
    my $gid  = $wanted{$name} || $userid{$name} || 0;
    my $kind = $first{$name}{repo} =~ /\@commandline/ ? 'rpm' : 'repo';
    push_grp($kind, $gid, $name, $last{$name}{desc});
}

for my $name (sort keys %removed) {
    next if $installed{$name};
    next if $replaced{$name};
    if ($first{$name} && mine($name)) {        next if !$DEV && subpkg($name);
        my $gid  = $wanted{$name} || $userid{$name} || 0;
        my $kind = ($first{$name}{repo} || '') =~ /\@commandline/ ? 'rpm' : 'repo';
        push_grp($kind, $gid, $name, ($last{$name} || $first{$name})->{desc});
        $G{"$kind\0$gid"}{items}[-1]{dead} = 1;
    }
}

# ---------- 输出 ----------
my ($BLUE, $OFF) = -t STDOUT ? ("\e[1;34m", "\e[0m") : ('', '');
my $STRIKE = -t STDOUT ? "\e[9m" : '';

sub rpm_arg {                       # 从命令行里找对应的 rpm 文件 / URL
    my ($name, $desc) = @_;
    my @t = grep { /\.rpm$/i } split /\s+/, $desc;
    return '' unless @t;
    return $t[0] if @t == 1;
    for (@t) { return $_ if spec_hits($name, $_) }
    return '';
}

sub line_of {                       # 一组的显示内容：仓库名一排 / rpm 文件一排
    my ($g, $mark) = @_;
    my (%seen, @out);
    for my $i (@{ $g->{items} }) {
        my $txt = $i->{name};
        if ($g->{kind} eq 'rpm') {
            $txt = rpm_arg($i->{name}, $i->{desc})
                || rpm_arg($i->{name}, ($first{ $i->{name} } || {})->{desc} || '')
                || $i->{name};
        }
        next if $seen{$txt}++;
        push @out, [ ($ord{ $i->{name} } // 1e6), $txt, $i->{dead} ];
    }
    my @s = sort { $a->[0] <=> $b->[0] || $a->[1] cmp $b->[1] } @out;
    return join ' ', map { $mark && $_->[2] ? ($STRIKE ? "$STRIKE$_->[1]$OFF" : "$_->[1]（已删）") : $_->[1] } @s;
}

# 分成「还有包留在系统里」和「整条命令都删光了」两类
my (@alive_repo, @alive_rpm, @gone_repo, @gone_rpm);
for my $k (keys %G) {
    my $g = $G{$k};
    my $alive = grep { !$_->{dead} } @{ $g->{items} };
    my $lst = $alive ? ($g->{kind} eq 'rpm' ? \@alive_rpm : \@alive_repo)
                     : ($g->{kind} eq 'rpm' ? \@gone_rpm  : \@gone_repo);
    push @$lst, $g;
}

sub emit {
    my ($title, $repo, $rpm, $mark) = @_;
    my @rs = sort { $a->{gid} <=> $b->{gid} } @$repo;
    my @rp = sort { $a->{gid} <=> $b->{gid} } @$rpm;
    my @r = grep { /\S/ } map { line_of($_, $mark) } @rs;
    my @p = grep { /\S/ } map { line_of($_, $mark) } @rp;
    print "\n$BLUE", "=" x 8, " $title ", "=" x 8, "$OFF\n";
    print "$BLUE\[源仓库]$OFF\n",    (@r ? map { "$_\n" } @r : "(无)\n");
    print "$BLUE\[rpm 文件/URL]$OFF\n", (@p ? map { "$_\n" } @p : "(无)\n");
}

emit('安装的软件',           \@alive_repo, \@alive_rpm, 1);
emit('安装后又删除的软件',   \@gone_repo,  \@gone_rpm,  0);
